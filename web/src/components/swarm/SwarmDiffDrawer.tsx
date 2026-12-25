import React, { useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  AlertTriangle,
  ArrowRightLeft,
  Check,
  ExternalLink,
  FileCode,
  GitBranch,
  GitMerge,
  Lock,
  MessageSquare,
  RefreshCw,
  Terminal,
  X,
} from 'lucide-react';
import type { NodeModelCatalogItem, SwarmMember, SwarmSummary } from '../../types/telemetry';
import {
  buildIdeFileDeepLink,
  decodeGitDiffPath,
  extractFirstChangedLine,
  getIdeOption,
  launchIdeUri,
  parseGitDiffHeaderPaths,
  resolveMemberWorkspaceTarget,
} from '../../utils/ideDeepLink';
import { IdeOpenMenu, useIdePrefs } from './IdeOpenMenu';

interface SwarmDiffDrawerProps {
  member: SwarmMember | null;
  swarm?: SwarmSummary | null;
  availableModels: NodeModelCatalogItem[];
  busyAction: string | null;
  syncing?: boolean;
  readOnly?: boolean;
  onClose: () => void;
  onRefreshDiff: (memberName: string) => void;
  onApproveMerge: (memberName: string, force: boolean) => void;
  onSwitchModel: (memberName: string, providerModel: string) => void;
  onRequestChanges: (memberName: string) => void;
  onToast?: (msg: string, tone?: 'info' | 'ok' | 'warn' | 'crit') => void;
}

interface ParsedDiffBlock {
  filePath: string;
  lines: string[];
  isDeleted?: boolean;
  isAdded?: boolean;
  isRenamed?: boolean;
}

function parseUnifiedDiff(patch: string): ParsedDiffBlock[] {
  if (!patch.trim()) return [];
  const blocks: ParsedDiffBlock[] = [];
  let current: ParsedDiffBlock | null = null;
  let inHeader = false;

  for (const rawLine of patch.split('\n')) {
    const cleanLine = rawLine.replace(/\r$/, '');
    if (cleanLine.startsWith('diff --git ')) {
      const parsedHeader = parseGitDiffHeaderPaths(cleanLine);
      let cleanPath = parsedHeader?.bPath || 'unknown';
      if (!parsedHeader) {
        const parts = cleanLine.split(' ');
        const bToken = parts[3] || parts[2] || 'unknown';
        cleanPath = decodeGitDiffPath(bToken) || 'unknown';
      }
      current = {
        filePath: cleanPath,
        lines: [rawLine],
        isRenamed: Boolean(parsedHeader && parsedHeader.aPath !== parsedHeader.bPath),
      };
      inHeader = true;
      blocks.push(current);
    } else {
      if (!current) {
        current = { filePath: 'patch', lines: [] };
        inHeader = true;
        blocks.push(current);
      }
      if (
        inHeader &&
        (cleanLine.startsWith('@@ ') ||
          cleanLine.startsWith('GIT binary patch') ||
          cleanLine.startsWith('Binary files '))
      ) {
        inHeader = false;
      }
      if (inHeader) {
        if (cleanLine.startsWith('new file mode ') || cleanLine.trim() === '--- /dev/null') {
          current.isAdded = true;
        } else if (
          cleanLine.startsWith('deleted file mode ') ||
          cleanLine.trim() === '+++ /dev/null'
        ) {
          current.isDeleted = true;
        } else if (cleanLine.startsWith('rename from ')) {
          current.isRenamed = true;
        } else if (cleanLine.startsWith('rename to ')) {
          current.isRenamed = true;
          const renamed = decodeGitDiffPath(cleanLine.slice('rename to '.length), {
            stripDiffPrefix: false,
          });
          if (renamed) current.filePath = renamed;
        } else if (cleanLine.startsWith('+++ ')) {
          const plusPath = decodeGitDiffPath(cleanLine.slice('+++ '.length));
          if (plusPath === '/dev/null') {
            current.isDeleted = true;
          } else if (plusPath) {
            current.filePath = plusPath;
          }
        } else if (cleanLine.startsWith('--- ')) {
          const minusPath = decodeGitDiffPath(cleanLine.slice('--- '.length));
          if (minusPath === '/dev/null') {
            current.isAdded = true;
          }
        }
      }
      current.lines.push(rawLine);
    }
  }
  return blocks;
}

export function familyBadgeStyle(family: string): { label: string; color: string; bg: string } {
  switch (family) {
    case 'gemini':
      return { label: 'GEMINI', color: 'var(--mx-accent-text)', bg: 'var(--mx-accent-tint)' };
    case 'claude':
      return { label: 'CLAUDE', color: 'var(--mx-warn-text)', bg: 'var(--mx-warn-tint)' };
    case 'codex':
      return { label: 'CODEX', color: 'var(--mx-ok-text)', bg: 'var(--mx-ok-tint)' };
    default:
      return {
        label: (family || 'CLI').toUpperCase(),
        color: 'var(--mx-text-secondary)',
        bg: 'var(--mx-surface-inset)',
      };
  }
}

export const SwarmDiffDrawer: React.FC<SwarmDiffDrawerProps> = ({
  member,
  swarm = null,
  availableModels,
  busyAction,
  syncing = false,
  readOnly = false,
  onClose,
  onRefreshDiff,
  onApproveMerge,
  onSwitchModel,
  onRequestChanges,
  onToast,
}) => {
  const [idePrefs] = useIdePrefs();
  const [activeTab, setActiveTab] = useState<'diff' | 'logs'>('diff');
  const [forceMerge, setForceMerge] = useState<boolean>(false);
  const [targetModel, setTargetModel] = useState<string>('');
  const oosSignature = (member?.out_of_scope_files || []).join('\0');
  const notify = (msg: string, tone?: 'info' | 'ok' | 'warn' | 'crit') => {
    onToast?.(msg, tone);
  };

  useEffect(() => {
    setForceMerge(false);
    setTargetModel('');
  }, [member?.swarm_id, member?.name, member?.head_commit, member?.diff_patch, oosSignature]);

  const nodeModels = useMemo(() => {
    if (!member) return [];
    const options: string[] = [];
    for (const item of availableModels) {
      if (item.node_id === member.node_id && item.status === 'available') {
        for (const m of item.models) {
          const full = `${item.provider}/${m}`;
          if (!options.includes(full)) options.push(full);
        }
      }
    }
    if (options.length === 0) {
      for (const item of availableModels) {
        if (item.status === 'available') {
          for (const m of item.models) {
            const full = `${item.provider}/${m}`;
            if (!options.includes(full)) options.push(full);
          }
        }
      }
    }
    if (options.length === 0) {
      options.push(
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
    return options;
  }, [availableModels, member]);

  const diffBlocks = useMemo(
    () => parseUnifiedDiff(member?.diff_patch || ''),
    [member?.diff_patch]
  );

  if (!member) return null;

  const fam = familyBadgeStyle(member.model_family);
  const outOfScopeSet = new Set(member.out_of_scope_files || []);
  const hasOutOfScope = outOfScopeSet.size > 0;
  const selectedSwitchModel = targetModel || nodeModels[0] || '';
  const filesStat = member.diff_stat?.files || [];
  const resolvedFilesCount =
    member.diff_stat?.files_count ??
    (member.diff_stat as { files_changed?: number } | undefined)?.files_changed ??
    filesStat.length;
  const untrackedSet = new Set(filesStat.filter((f) => f.untracked).map((f) => f.path));
  const workspaceTarget = resolveMemberWorkspaceTarget(member, swarm);
  const ideOpt = getIdeOption(idePrefs.ide);

  const drawerContent = (
    <div
      className="fixed inset-0 z-50 !mt-0 flex justify-end"
      style={{ backgroundColor: 'var(--mx-scrim)' }}
      onClick={onClose}
    >
      <div
        className="w-full max-w-4xl h-full border-l flex flex-col overflow-hidden"
        style={{
          backgroundColor: 'var(--mx-bg-shell)',
          borderColor: 'var(--mx-border-default)',
        }}
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div
          className="px-4 py-3 border-b flex items-start justify-between gap-3"
          style={{
            backgroundColor: 'var(--mx-surface)',
            borderColor: 'var(--mx-border-subtle)',
          }}
        >
          <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1 min-w-0 flex-1">
            <span
              className="mx-mono text-[14px] font-semibold truncate max-w-full"
              style={{ color: 'var(--mx-text-primary)' }}
            >
              @{member.name}
            </span>
            <span
              className="mx-mono text-[10px] px-1.5 py-[1px] rounded-[2px] font-medium shrink-0"
              style={{ backgroundColor: fam.bg, color: fam.color }}
            >
              {fam.label}
            </span>
            <span
              className="mx-mono text-[11px] truncate max-w-full"
              style={{ color: 'var(--mx-text-secondary)' }}
            >
              {member.provider_model || member.agent_kind} · {member.node_id} ({member.driver})
            </span>
          </div>

          <div className="flex items-center gap-1.5 sm:gap-2 shrink-0">
            <IdeOpenMenu target={workspaceTarget} compact onToast={notify} align="right" />
            {!readOnly && (
              <button
                type="button"
                disabled={busyAction !== null}
                onClick={() => onRefreshDiff(member.name)}
                className="px-2.5 py-1 rounded-[4px] border mx-mono text-[11px] flex items-center gap-1.5 hover:opacity-90 disabled:opacity-50"
                style={{
                  backgroundColor: 'var(--mx-surface-raised)',
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-primary)',
                }}
              >
                <RefreshCw
                  size={12}
                  className={busyAction === 'refresh_diff' ? 'animate-spin' : ''}
                />
                <span>刷新快照</span>
              </button>
            )}
            <button
              type="button"
              onClick={onClose}
              className="p-1.5 rounded-[4px] hover:opacity-80"
              style={{ color: 'var(--mx-text-secondary)' }}
              aria-label="关闭审阅面板"
            >
              <X size={16} />
            </button>
          </div>
        </div>

        {/* Metadata & Safety Strip */}
        <div
          className="px-4 py-2.5 border-b flex flex-wrap items-center justify-between gap-2 text-[11.5px] mx-mono"
          style={{
            backgroundColor: 'var(--mx-surface-inset)',
            borderColor: 'var(--mx-border-subtle)',
            color: 'var(--mx-text-secondary)',
          }}
        >
          <div className="flex flex-wrap items-center gap-3">
            <span className="inline-flex items-center gap-1">
              <GitBranch size={12} style={{ color: 'var(--mx-accent-text)' }} />
              <span>{member.branch_name || member.workspace_mode}</span>
            </span>
            {member.head_commit && (
              <span>HEAD: {member.head_commit.slice(0, 8)}</span>
            )}
            {member.merged_commit && (
              <span
                className="px-1.5 py-[1px] rounded-[2px] inline-flex items-center gap-1"
                style={{ backgroundColor: 'var(--mx-ok-tint)', color: 'var(--mx-ok-text)' }}
              >
                <Check size={11} />
                已合入 ({member.merged_commit.slice(0, 8)})
              </span>
            )}
            {member.owned_paths.length > 0 && (
              <span className="inline-flex items-center gap-1">
                <Lock size={11} />
                <span>切片: {member.owned_paths.join(', ')}</span>
              </span>
            )}
          </div>

          <div className="flex items-center gap-2">
            <span style={{ color: 'var(--mx-ok-text)' }}>
              +{member.diff_stat?.insertions ?? 0}
            </span>
            <span style={{ color: 'var(--mx-crit-text)' }}>
              -{member.diff_stat?.deletions ?? 0}
            </span>
            <span>({resolvedFilesCount} files)</span>
          </div>
        </div>

        {/* Out-of-Scope or Quota Alert Banner */}
        {hasOutOfScope && (
          <div
            className="px-4 py-2 border-b flex flex-wrap items-center justify-between gap-2 text-[11.5px] mx-mono"
            style={{
              backgroundColor: 'var(--mx-warn-tint)',
              borderColor: 'var(--mx-border-default)',
              color: 'var(--mx-warn-text)',
            }}
          >
            <div className="flex items-center gap-2">
              <AlertTriangle size={14} />
              <span>
                [out-of-scope] 检测到 {member.out_of_scope_files.length} 个超出声明切片范围的文件改动：
                {member.out_of_scope_files.join(', ')}
              </span>
            </div>
            {!readOnly && (
              <label className="inline-flex items-center gap-1.5 cursor-pointer select-none">
                <input
                  type="checkbox"
                  checked={forceMerge}
                  onChange={(e) => setForceMerge(e.target.checked)}
                />
                <span>我已核验无误，允许强制合入</span>
              </label>
            )}
          </div>
        )}

        {/* Hot Model Switch Bar (hidden in read-only completed/archived mode) */}
        {!readOnly && (
        <div
          className="px-4 py-2 border-b flex flex-wrap items-center justify-between gap-2 text-[11.5px]"
          style={{
            backgroundColor:
              member.block_reason === 'quota' ? 'var(--mx-crit-tint)' : 'var(--mx-surface)',
            borderColor: 'var(--mx-border-subtle)',
          }}
        >
          <div className="flex items-center gap-2">
            <ArrowRightLeft
              size={13}
              style={{
                color:
                  member.block_reason === 'quota'
                    ? 'var(--mx-crit-text)'
                    : 'var(--mx-text-tertiary)',
              }}
            />
            <span
              style={{
                color:
                  member.block_reason === 'quota'
                    ? 'var(--mx-crit-text)'
                    : 'var(--mx-text-secondary)',
              }}
            >
              {member.block_reason === 'quota'
                ? '当前模型配额耗尽已挂起，选择可用备用模型/挡位保留上下文热切：'
                : '在线切换模型或推理挡位（保留工作树与黑板历史）：'}
            </span>
          </div>
          <div className="flex items-center gap-2">
            <select
              value={selectedSwitchModel}
              onChange={(e) => setTargetModel(e.target.value)}
              className="h-7 px-2 rounded-[4px] border mx-mono text-[11px] focus:outline-none"
              style={{
                backgroundColor: 'var(--mx-surface-inset)',
                borderColor: 'var(--mx-border-default)',
                color: 'var(--mx-text-primary)',
              }}
            >
              {nodeModels.map((opt) => (
                <option key={opt} value={opt}>
                  {opt}
                </option>
              ))}
            </select>
            <button
              type="button"
              disabled={busyAction !== null || !selectedSwitchModel}
              onClick={() => onSwitchModel(member.name, selectedSwitchModel)}
              className="h-7 px-2.5 rounded-[4px] border mx-mono text-[11px] hover:opacity-90 disabled:opacity-50"
              style={{
                backgroundColor: 'var(--mx-surface-raised)',
                borderColor: 'var(--mx-border-default)',
                color: 'var(--mx-text-primary)',
              }}
            >
              热切模型 / 挡位
            </button>
          </div>
        </div>
        )}

        {/* Sub-Tabs: Inline Diff vs Execution Logs */}
        <div
          className="px-4 h-9 border-b flex items-center justify-between"
          style={{
            backgroundColor: 'var(--mx-surface)',
            borderColor: 'var(--mx-border-subtle)',
          }}
        >
          <div className="flex items-center gap-4 h-full">
            <button
              type="button"
              onClick={() => setActiveTab('diff')}
              className="h-full text-[12px] font-medium flex items-center gap-1.5 border-b-2 transition-colors"
              style={{
                borderColor: activeTab === 'diff' ? 'var(--mx-accent)' : 'transparent',
                color:
                  activeTab === 'diff' ? 'var(--mx-text-primary)' : 'var(--mx-text-secondary)',
              }}
            >
              <FileCode size={13} />
              <span>Inline Diff ({diffBlocks.length})</span>
            </button>
            <button
              type="button"
              onClick={() => setActiveTab('logs')}
              className="h-full text-[12px] font-medium flex items-center gap-1.5 border-b-2 transition-colors"
              style={{
                borderColor: activeTab === 'logs' ? 'var(--mx-accent)' : 'transparent',
                color:
                  activeTab === 'logs' ? 'var(--mx-text-primary)' : 'var(--mx-text-secondary)',
              }}
            >
              <Terminal size={13} />
              <span>执行日志尾 ({member.log_tail?.length ?? 0})</span>
            </button>
          </div>

          {member.diff_stat?.diff_truncated && activeTab === 'diff' && (
            <span className="mx-mono text-[10.5px]" style={{ color: 'var(--mx-warn-text)' }}>
              Diff 已按 64 KiB 配额上限截断预览
            </span>
          )}
        </div>

        {/* Main Content Body */}
        <div
          className="flex-1 overflow-y-auto p-4 space-y-3"
          style={{ backgroundColor: 'var(--mx-bg-canvas)' }}
        >
          {activeTab === 'diff' ? (
            <>
              {filesStat.length > 0 && (
                <div
                  className="p-2.5 rounded-[4px] border space-y-1 mx-mono text-[11px]"
                  style={{
                    backgroundColor: 'var(--mx-surface)',
                    borderColor: 'var(--mx-border-subtle)',
                  }}
                >
                  {filesStat.map((f) => {
                    const oos = outOfScopeSet.has(f.path);
                    return (
                      <div key={f.path} className="flex items-center justify-between gap-2">
                        <span
                          className="truncate"
                          style={{
                            color: oos ? 'var(--mx-warn-text)' : 'var(--mx-text-primary)',
                          }}
                        >
                          {f.path}
                          {f.untracked ? ' (new)' : ''}
                          {oos ? ' [OUT-OF-SCOPE]' : ''}
                        </span>
                        <span className="shrink-0">
                          <span style={{ color: 'var(--mx-ok-text)' }}>+{f.additions}</span>{' '}
                          <span style={{ color: 'var(--mx-crit-text)' }}>-{f.deletions}</span>
                        </span>
                      </div>
                    );
                  })}
                </div>
              )}

              {diffBlocks.length === 0 ? (
                <div
                  className="p-8 rounded-[4px] border text-center mx-mono text-[12px]"
                  style={{
                    backgroundColor: 'var(--mx-surface)',
                    borderColor: 'var(--mx-border-subtle)',
                    color: 'var(--mx-text-tertiary)',
                  }}
                >
                  暂无 Diff 快照（点击右上角「刷新快照」或在 Worker Turn 结束时自动采集）
                </div>
              ) : (
                diffBlocks.map((blk, idx) => {
                  const oos = outOfScopeSet.has(blk.filePath);
                  const firstLine = extractFirstChangedLine(blk.lines);
                  const isNewFile = Boolean(blk.isAdded) || untrackedSet.has(blk.filePath);
                  const isRenamedTarget = Boolean(blk.isRenamed);
                  const isUnmergedReclaimedNewOrRenamed =
                    (isNewFile || isRenamedTarget) &&
                    !member.merged_commit &&
                    workspaceTarget.kind === 'repo_fallback';
                  const canResolveFile =
                    workspaceTarget.available &&
                    !blk.isDeleted &&
                    !isUnmergedReclaimedNewOrRenamed &&
                    blk.filePath !== 'patch' &&
                    blk.filePath !== 'unknown';
                  const fileLinkRes = canResolveFile
                    ? buildIdeFileDeepLink(
                        workspaceTarget.path,
                        blk.filePath,
                        workspaceTarget.nodeId,
                        firstLine,
                        idePrefs
                      )
                    : null;
                  const fileJumpDisabledReason = blk.isDeleted
                    ? '文件已删除，无法在 IDE 中定位打开'
                    : isUnmergedReclaimedNewOrRenamed
                    ? isRenamedTarget && !isNewFile
                      ? '该重命名目标尚未合入主仓且临时 Worktree 已回收'
                      : '该新增文件尚未合入主仓且临时 Worktree 已回收'
                    : !workspaceTarget.available
                    ? workspaceTarget.hint || '工作区路径不可用'
                    : fileLinkRes && !fileLinkRes.ok
                    ? fileLinkRes.error
                    : !canResolveFile
                    ? '无法识别目标文件路径'
                    : null;
                  return (
                    <div
                      key={`${blk.filePath}-${idx}`}
                      className="rounded-[4px] border overflow-hidden"
                      style={{
                        borderColor: oos ? 'var(--mx-warn)' : 'var(--mx-border-default)',
                        backgroundColor: 'var(--mx-terminal)',
                      }}
                    >
                      <div
                        className="px-3 py-1.5 border-b mx-mono text-[11.5px] flex flex-wrap items-center justify-between gap-2"
                        style={{
                          backgroundColor: 'var(--mx-surface)',
                          borderColor: 'var(--mx-border-subtle)',
                          color: oos ? 'var(--mx-warn-text)' : 'var(--mx-text-primary)',
                        }}
                      >
                        <span className="min-w-0 truncate">
                          {blk.filePath}
                          {blk.isDeleted ? ' (deleted)' : ''}
                        </span>
                        <div className="flex items-center gap-2 shrink-0">
                          {oos && <span className="text-[10px]">OUT-OF-SCOPE</span>}
                          <button
                            type="button"
                            disabled={!fileLinkRes?.ok}
                            onClick={() => {
                              if (!fileLinkRes?.ok) {
                                notify(fileJumpDisabledReason || '无法生成文件深链', 'warn');
                                return;
                              }
                              launchIdeUri(fileLinkRes.uri);
                              const modeLabel =
                                fileLinkRes.mode === 'remote-ssh'
                                  ? `Remote-SSH (${fileLinkRes.sshHost})`
                                  : '本机 file://';
                              const msg = `正在唤起 ${ideOpt.label} [${modeLabel}] 打开 ${blk.filePath}:${firstLine}`;
                              if (workspaceTarget.kind === 'repo_fallback' && workspaceTarget.hint) {
                                notify(`${workspaceTarget.hint} · ${msg}`, 'warn');
                              } else {
                                notify(msg, 'info');
                              }
                            }}
                            title={
                              fileLinkRes?.ok
                                ? `${ideOpt.label} 打开 ${blk.filePath}:${firstLine}${
                                    workspaceTarget.hint ? `\n⚠ ${workspaceTarget.hint}` : ''
                                  }`
                                : fileJumpDisabledReason || '无法打开文件'
                            }
                            className="h-6 px-2 rounded-[3px] border text-[10px] inline-flex items-center gap-1 hover:opacity-90 disabled:opacity-40 disabled:cursor-not-allowed"
                            style={{
                              backgroundColor:
                                workspaceTarget.kind === 'repo_fallback'
                                  ? 'var(--mx-warn-tint)'
                                  : 'var(--mx-accent-tint)',
                              borderColor:
                                workspaceTarget.kind === 'repo_fallback'
                                  ? 'var(--mx-warn)'
                                  : 'var(--mx-accent)',
                              color:
                                workspaceTarget.kind === 'repo_fallback'
                                  ? 'var(--mx-warn-text)'
                                  : 'var(--mx-accent-text)',
                            }}
                          >
                            <ExternalLink size={10} />
                            <span>在 IDE 打开 (:L{firstLine})</span>
                          </button>
                        </div>
                      </div>
                      <pre className="p-2.5 overflow-x-auto mx-mono text-[11.5px] leading-[1.5]">
                        {blk.lines.map((ln, lIdx) => {
                          let color = 'var(--mx-terminal-text)';
                          let bg = 'transparent';
                          if (ln.startsWith('+++') || ln.startsWith('---') || ln.startsWith('diff ')) {
                            color = 'var(--mx-terminal-muted)';
                          } else if (ln.startsWith('@@')) {
                            color = '#2DD4E6';
                          } else if (ln.startsWith('+')) {
                            color = '#3DD68C';
                            bg = 'rgba(61, 214, 140, 0.12)';
                          } else if (ln.startsWith('-')) {
                            color = '#FF5D5D';
                            bg = 'rgba(255, 93, 93, 0.12)';
                          }
                          return (
                            <div
                              key={lIdx}
                              className="px-1.5 whitespace-pre"
                              style={{ color, backgroundColor: bg }}
                            >
                              {ln || ' '}
                            </div>
                          );
                        })}
                      </pre>
                    </div>
                  );
                })
              )}
            </>
          ) : (
            <div
              className="rounded-[4px] border p-3 mx-mono text-[11.5px] leading-[1.55] overflow-x-auto"
              style={{
                backgroundColor: 'var(--mx-terminal)',
                borderColor: 'var(--mx-border-default)',
                color: 'var(--mx-terminal-text)',
              }}
            >
              {member.log_tail && member.log_tail.length > 0 ? (
                member.log_tail.map((ln, idx) => (
                  <div key={idx} className="whitespace-pre-wrap break-all">
                    {ln}
                  </div>
                ))
              ) : (
                <div style={{ color: 'var(--mx-terminal-muted)' }}>暂无最新执行日志尾</div>
              )}
            </div>
          )}
        </div>

        {/* Footer Action Bar */}
        {!readOnly && member.name !== 'coordinator' && (
          <div
            className="px-4 py-3 border-t flex flex-wrap items-center justify-between gap-2"
            style={{
              backgroundColor: 'var(--mx-surface)',
              borderColor: 'var(--mx-border-subtle)',
            }}
          >
            <button
              type="button"
              onClick={() => {
                onRequestChanges(member.name);
                onClose();
              }}
              className="px-3 py-1.5 rounded-[4px] border mx-mono text-[12px] inline-flex items-center gap-1.5 hover:opacity-90"
              style={{
                backgroundColor: 'var(--mx-surface-raised)',
                borderColor: 'var(--mx-border-default)',
                color: 'var(--mx-text-primary)',
              }}
            >
              <MessageSquare size={13} />
              <span>打回修改 (@{member.name})</span>
            </button>

            <button
              type="button"
              disabled={
                busyAction !== null ||
                syncing ||
                member.state === 'killed' ||
                (hasOutOfScope && !forceMerge)
              }
              onClick={() => onApproveMerge(member.name, hasOutOfScope ? forceMerge : false)}
              className="px-3.5 py-1.5 rounded-[4px] border mx-mono text-[12px] font-medium inline-flex items-center gap-1.5 hover:opacity-95 disabled:opacity-45"
              style={{
                backgroundColor: 'var(--mx-ok)',
                borderColor: 'var(--mx-ok)',
                color: '#08100C',
              }}
            >
              <GitMerge size={13} />
              <span>
                {member.merged_commit ? '重新合入切片' : 'Approve & Merge 合入主分支'}
              </span>
            </button>
          </div>
        )}
      </div>
    </div>
  );

  return typeof document !== 'undefined'
    ? createPortal(drawerContent, document.body)
    : drawerContent;
};
