import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  AlertTriangle,
  Check,
  ChevronDown,
  Copy,
  ExternalLink,
  FolderGit2,
  RotateCcw,
  Terminal,
} from 'lucide-react';
import {
  IDE_OPTIONS,
  IDE_PREFS_CHANGE_EVENT,
  IDE_PREFS_STORAGE_KEY,
  buildIdeWorkspaceDeepLink,
  buildSshTerminalCommand,
  getIdeOption,
  isValidSshHost,
  launchIdeUri,
  loadIdePrefs,
  resolveSshHost,
  saveIdePrefs,
  type IdeId,
  type IdeOpenMode,
  type IdePrefs,
  type IdeWorkspaceTarget,
} from '../../utils/ideDeepLink';

export function useIdePrefs(): [IdePrefs, (updater: (prev: IdePrefs) => IdePrefs) => void] {
  const [prefs, setPrefs] = useState<IdePrefs>(() => loadIdePrefs());

  useEffect(() => {
    const onCustom = (ev: Event) => {
      const detail = (ev as CustomEvent<IdePrefs>).detail;
      if (detail) {
        setPrefs(detail);
      } else {
        setPrefs(loadIdePrefs());
      }
    };
    const onStorage = (ev: StorageEvent) => {
      if (ev.key === null || ev.key === IDE_PREFS_STORAGE_KEY) {
        setPrefs(loadIdePrefs());
      }
    };
    window.addEventListener(IDE_PREFS_CHANGE_EVENT, onCustom);
    window.addEventListener('storage', onStorage);
    return () => {
      window.removeEventListener(IDE_PREFS_CHANGE_EVENT, onCustom);
      window.removeEventListener('storage', onStorage);
    };
  }, []);

  const updatePrefs = useCallback((updater: (prev: IdePrefs) => IdePrefs) => {
    const current = loadIdePrefs();
    const next = saveIdePrefs(updater(current));
    setPrefs(next);
  }, []);

  return [prefs, updatePrefs];
}

async function copyTextSafe(text: string): Promise<boolean> {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fallback below
    }
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', 'true');
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    ta.style.left = '-9999px';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    return ok;
  } catch {
    return false;
  }
}

export interface IdeOpenMenuProps {
  target: IdeWorkspaceTarget;
  compact?: boolean;
  align?: 'left' | 'right';
  onToast: (msg: string, tone?: 'info' | 'ok' | 'warn' | 'crit') => void;
  className?: string;
}

const POPOVER_WIDTH = 288;
const POPOVER_GAP = 6;

export const IdeOpenMenu: React.FC<IdeOpenMenuProps> = ({
  target,
  compact = false,
  align = 'right',
  onToast,
  className = '',
}) => {
  const [prefs, updatePrefs] = useIdePrefs();
  const [open, setOpen] = useState<boolean>(false);
  const [aliasDraft, setAliasDraft] = useState<string>('');
  const [aliasError, setAliasError] = useState<string | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [popoverPos, setPopoverPos] = useState<{
    top: number;
    left: number;
    width: number;
    maxHeight: number;
    placeAbove: boolean;
  }>({
    top: 0,
    left: 0,
    width: POPOVER_WIDTH,
    maxHeight: 360,
    placeAbove: false,
  });

  const groupRef = useRef<HTMLDivElement | null>(null);
  const chevronBtnRef = useRef<HTMLButtonElement | null>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);

  const ideOpt = getIdeOption(prefs.ide);
  const resolvedHost = resolveSshHost(target.nodeId, prefs);
  const customAlias = prefs.sshHostAliases[target.nodeId] || '';
  const sshCmd = target.available ? buildSshTerminalCommand(resolvedHost, target.path) : null;

  useEffect(() => {
    if (open) {
      setAliasDraft(customAlias || target.nodeId || '');
      setAliasError(null);
    }
  }, [open, customAlias, target.nodeId]);

  const reposition = useCallback(() => {
    const anchor = groupRef.current;
    if (!anchor) return;
    const rect = anchor.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const width = Math.min(POPOVER_WIDTH, Math.max(232, vw - 16));
    const naturalHeight = popoverRef.current?.scrollHeight || 296;
    const bottomSafeMargin = vw < 480 ? 48 : 10;
    const maxAvailBelow = Math.max(120, vh - rect.bottom - POPOVER_GAP - bottomSafeMargin);
    const maxAvailAbove = Math.max(120, rect.top - POPOVER_GAP - 10);

    const placeAbove =
      rect.bottom + POPOVER_GAP + naturalHeight > vh - bottomSafeMargin &&
      maxAvailAbove > maxAvailBelow;
    const maxHeight = Math.max(140, placeAbove ? maxAvailAbove : Math.max(maxAvailBelow, vh - 20));
    const effectiveHeight = Math.min(naturalHeight, maxHeight);
    const top = placeAbove
      ? Math.max(8, rect.top - POPOVER_GAP - effectiveHeight)
      : Math.max(8, Math.min(vh - effectiveHeight - 8, rect.bottom + POPOVER_GAP));

    let left = align === 'right' ? rect.right - width : rect.left;
    if (left + width > vw - 8) left = vw - width - 8;
    if (left < 8) left = 8;

    setPopoverPos({ top, left, width, maxHeight, placeAbove });
  }, [align]);

  useLayoutEffect(() => {
    if (!open) return;
    reposition();
  }, [open, reposition, target.hint, aliasError]);

  useEffect(() => {
    if (!open) return;
    const focusTimer = window.setTimeout(() => {
      const firstBtn = popoverRef.current?.querySelector<HTMLElement>(
        'button:not(:disabled), input:not(:disabled)'
      );
      firstBtn?.focus({ preventScroll: true });
    }, 0);
    const onPointerDown = (ev: MouseEvent | PointerEvent) => {
      const node = ev.target as Node | null;
      if (!node) return;
      if (groupRef.current?.contains(node) || popoverRef.current?.contains(node)) return;
      setOpen(false);
    };
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape') {
        ev.stopPropagation();
        setOpen(false);
        chevronBtnRef.current?.focus();
      }
    };
    const onScrollOrResize = () => {
      reposition();
    };
    document.addEventListener('pointerdown', onPointerDown, true);
    document.addEventListener('keydown', onKeyDown, true);
    window.addEventListener('resize', onScrollOrResize);
    window.addEventListener('scroll', onScrollOrResize, true);
    return () => {
      window.clearTimeout(focusTimer);
      document.removeEventListener('pointerdown', onPointerDown, true);
      document.removeEventListener('keydown', onKeyDown, true);
      window.removeEventListener('resize', onScrollOrResize);
      window.removeEventListener('scroll', onScrollOrResize, true);
    };
  }, [open, reposition]);

  const handlePrimaryOpen = () => {
    if (!target.available) {
      onToast(target.hint || '当前工作区路径不可用', 'warn');
      return;
    }
    const res = buildIdeWorkspaceDeepLink(target.path, target.nodeId, prefs);
    if (!res.ok) {
      onToast(res.error, 'warn');
      return;
    }
    launchIdeUri(res.uri);
    const modeLabel = res.mode === 'remote-ssh' ? `Remote-SSH (${res.sshHost})` : '本机 file://';
    const baseMsg = `正在唤起 ${ideOpt.label} [${modeLabel}] 打开 ${target.path}`;
    if (target.kind === 'repo_fallback' && target.hint) {
      onToast(`${target.hint} · ${baseMsg}`, 'warn');
    } else {
      onToast(baseMsg, 'info');
    }
  };

  const handleSelectIde = (ide: IdeId) => {
    updatePrefs((prev) => ({ ...prev, ide }));
  };

  const handleSelectMode = (mode: IdeOpenMode) => {
    updatePrefs((prev) => ({ ...prev, mode }));
  };

  const handleSaveAlias = () => {
    const trimmed = aliasDraft.trim();
    if (!trimmed || trimmed === target.nodeId) {
      updatePrefs((prev) => {
        const nextAliases = { ...prev.sshHostAliases };
        delete nextAliases[target.nodeId];
        return { ...prev, sshHostAliases: nextAliases };
      });
      setAliasError(null);
      setAliasDraft(target.nodeId);
      onToast(`已恢复节点 ${target.nodeId} 默认 SSH Host 别名`, 'ok');
      return;
    }
    if (!isValidSshHost(trimmed)) {
      setAliasError('仅允许字母、数字、.、_、-，且不能以 - 开头');
      return;
    }
    setAliasError(null);
    updatePrefs((prev) => ({
      ...prev,
      sshHostAliases: { ...prev.sshHostAliases, [target.nodeId]: trimmed },
    }));
    onToast(`已保存 ${target.nodeId} → ${trimmed}`, 'ok');
  };

  const handleResetAlias = () => {
    updatePrefs((prev) => {
      const nextAliases = { ...prev.sshHostAliases };
      delete nextAliases[target.nodeId];
      return { ...prev, sshHostAliases: nextAliases };
    });
    setAliasDraft(target.nodeId);
    setAliasError(null);
    onToast(`已重置 ${target.nodeId} SSH Host 别名`, 'info');
  };

  const handleCopy = async (key: string, text: string, label: string) => {
    const ok = await copyTextSafe(text);
    if (!ok) {
      onToast(`复制${label}失败，请手动复制`, 'warn');
      return;
    }
    setCopiedKey(key);
    onToast(`已复制${label}`, 'ok');
    window.setTimeout(() => setCopiedKey((c) => (c === key ? null : c)), 1600);
  };

  const primaryLabel = !target.available
    ? compact
      ? 'IDE 不可用'
      : '工作区不可用'
    : compact
    ? target.kind === 'repo_fallback'
      ? '打开主仓'
      : 'IDE 打开'
    : `${ideOpt.shortLabel} · ${target.label}`;

  const modeSummary =
    prefs.mode === 'remote-ssh' ? `Remote-SSH (${resolvedHost || '?'})` : '本机 file://';
  const primaryTitle = target.available
    ? `${ideOpt.label} · ${target.label} · ${modeSummary}\n${target.path}${
        target.hint ? `\n⚠ ${target.hint}` : ''
      }`
    : target.hint || '工作区路径不可用';

  const heightCls = compact ? 'h-6 min-h-[24px] text-[10.5px]' : 'h-7 min-h-[28px] text-[11px]';
  const isFallback = target.kind === 'repo_fallback';

  const fgAccent = isFallback ? 'var(--mx-warn-text)' : 'var(--mx-accent-text)';
  const borderAccent = isFallback ? 'var(--mx-warn)' : 'var(--mx-accent)';

  return (
    <div ref={groupRef} className={`inline-flex items-stretch shrink-0 ${className}`}>
      <button
        type="button"
        disabled={!target.available}
        onClick={handlePrimaryOpen}
        title={primaryTitle}
        className={`${heightCls} px-2 rounded-l-[3px] border mx-mono inline-flex items-center gap-1 transition-opacity hover:opacity-90 disabled:opacity-45 disabled:cursor-not-allowed`}
        style={{
          backgroundColor: isFallback ? 'var(--mx-warn-tint)' : 'var(--mx-accent-tint)',
          borderColor: borderAccent,
          color: fgAccent,
        }}
      >
        {isFallback ? <AlertTriangle size={10} /> : <ExternalLink size={10} />}
        <span className="whitespace-nowrap">{primaryLabel}</span>
      </button>

      <button
        ref={chevronBtnRef}
        type="button"
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-label="IDE 打开设置与快捷复制"
        title="切换 IDE / Remote-SSH 模式 / Host 别名 / 复制命令"
        onClick={() => setOpen((v) => !v)}
        className={`${heightCls} min-w-[24px] min-h-[24px] px-1.5 rounded-r-[3px] border-y border-r mx-mono inline-flex items-center justify-center transition-opacity hover:opacity-90`}
        style={{
          backgroundColor: open ? 'var(--mx-surface-raised)' : 'var(--mx-surface)',
          borderColor: borderAccent,
          color: fgAccent,
        }}
      >
        <ChevronDown
          size={11}
          style={{
            transform: open ? 'rotate(180deg)' : 'none',
            transition: 'transform 120ms ease',
          }}
        />
      </button>

      {open &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={popoverRef}
            role="dialog"
            aria-label="IDE 打开设置与快捷复制"
            onClick={(e) => e.stopPropagation()}
            className="fixed z-[90] rounded-[6px] border p-3 space-y-2.5 mx-mono text-[11px] overflow-y-auto"
            style={{
              top: popoverPos.top,
              left: popoverPos.left,
              width: popoverPos.width,
              maxHeight: popoverPos.maxHeight,
              backgroundColor: 'var(--mx-surface-raised)',
              borderColor: 'var(--mx-border-strong)',
              boxShadow: 'var(--mx-raised-shadow)',
              color: 'var(--mx-text-primary)',
            }}
          >
            {/* Target Header */}
            <div
              className="pb-2 border-b space-y-1"
              style={{ borderColor: 'var(--mx-border-subtle)' }}
            >
              <div className="flex items-center justify-between gap-2">
                <span className="inline-flex items-center gap-1.5 font-semibold truncate">
                  <FolderGit2 size={12} style={{ color: 'var(--mx-accent-text)' }} />
                  <span>{target.nodeId || '未知节点'}</span>
                </span>
                <span
                  className="text-[9.5px] px-1.5 py-[0.5px] rounded-[2px] shrink-0"
                  style={{
                    backgroundColor:
                      target.kind === 'worktree'
                        ? 'var(--mx-ok-tint)'
                        : isFallback
                        ? 'var(--mx-warn-tint)'
                        : 'var(--mx-surface-inset)',
                    color:
                      target.kind === 'worktree'
                        ? 'var(--mx-ok-text)'
                        : isFallback
                        ? 'var(--mx-warn-text)'
                        : 'var(--mx-text-secondary)',
                  }}
                >
                  {target.kind === 'worktree'
                    ? 'Worktree'
                    : isFallback
                    ? '回退主仓'
                    : target.available
                    ? '集成主仓'
                    : '不可用'}
                </span>
              </div>
              {target.path && (
                <div
                  className="text-[10px] truncate"
                  title={target.path}
                  style={{ color: 'var(--mx-text-tertiary)' }}
                >
                  {target.path}
                </div>
              )}
              {target.hint && (
                <div
                  className="px-2 py-1 rounded-[3px] text-[10px] flex items-start gap-1.5"
                  style={{
                    backgroundColor: 'var(--mx-warn-tint)',
                    color: 'var(--mx-warn-text)',
                  }}
                >
                  <AlertTriangle size={11} className="shrink-0 mt-[1px]" />
                  <span>{target.hint}</span>
                </div>
              )}
            </div>

            {/* IDE Selector */}
            <div className="space-y-1">
              <div className="text-[10px]" style={{ color: 'var(--mx-text-tertiary)' }}>
                默认编辑器协议
              </div>
              <div className="grid grid-cols-2 gap-1">
                {IDE_OPTIONS.map((opt) => {
                  const active = prefs.ide === opt.id;
                  return (
                    <button
                      key={opt.id}
                      type="button"
                      onClick={() => handleSelectIde(opt.id)}
                      className="h-6 px-2 rounded-[3px] border text-[10.5px] flex items-center justify-between transition-colors"
                      style={{
                        backgroundColor: active ? 'var(--mx-accent-tint)' : 'var(--mx-surface)',
                        borderColor: active ? 'var(--mx-accent)' : 'var(--mx-border-default)',
                        color: active ? 'var(--mx-accent-text)' : 'var(--mx-text-secondary)',
                      }}
                    >
                      <span className="truncate">{opt.shortLabel}</span>
                      {active && <Check size={10} />}
                    </button>
                  );
                })}
              </div>
            </div>

            {/* Open Mode Switch */}
            <div className="space-y-1">
              <div className="text-[10px]" style={{ color: 'var(--mx-text-tertiary)' }}>
                打开模式
              </div>
              <div className="grid grid-cols-2 gap-1">
                <button
                  type="button"
                  onClick={() => handleSelectMode('remote-ssh')}
                  className="h-6 px-2 rounded-[3px] border text-[10px] truncate"
                  style={{
                    backgroundColor:
                      prefs.mode === 'remote-ssh' ? 'var(--mx-accent-tint)' : 'var(--mx-surface)',
                    borderColor:
                      prefs.mode === 'remote-ssh'
                        ? 'var(--mx-accent)'
                        : 'var(--mx-border-default)',
                    color:
                      prefs.mode === 'remote-ssh'
                        ? 'var(--mx-accent-text)'
                        : 'var(--mx-text-secondary)',
                  }}
                  title={`Remote-SSH (${resolvedHost || target.nodeId})`}
                >
                  Remote-SSH ({resolvedHost || '?'})
                </button>
                <button
                  type="button"
                  onClick={() => handleSelectMode('local-file')}
                  className="h-6 px-2 rounded-[3px] border text-[10px] truncate"
                  style={{
                    backgroundColor:
                      prefs.mode === 'local-file' ? 'var(--mx-accent-tint)' : 'var(--mx-surface)',
                    borderColor:
                      prefs.mode === 'local-file'
                        ? 'var(--mx-accent)'
                        : 'var(--mx-border-default)',
                    color:
                      prefs.mode === 'local-file'
                        ? 'var(--mx-accent-text)'
                        : 'var(--mx-text-secondary)',
                  }}
                >
                  本机直开 (file://)
                </button>
              </div>
            </div>

            {/* SSH Host Alias Inline Editor */}
            {target.nodeId && (
              <div className="space-y-1">
                <div className="flex items-center justify-between text-[10px]">
                  <span style={{ color: 'var(--mx-text-tertiary)' }}>
                    SSH Host 别名 ({target.nodeId})
                  </span>
                  {customAlias && (
                    <button
                      type="button"
                      onClick={handleResetAlias}
                      className="inline-flex items-center gap-0.5 hover:opacity-80"
                      style={{ color: 'var(--mx-text-secondary)' }}
                    >
                      <RotateCcw size={9} />
                      <span>重置</span>
                    </button>
                  )}
                </div>
                <div className="flex items-center gap-1">
                  <input
                    type="text"
                    value={aliasDraft}
                    onChange={(e) => {
                      setAliasDraft(e.target.value);
                      if (aliasError) setAliasError(null);
                    }}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        e.preventDefault();
                        handleSaveAlias();
                      }
                    }}
                    placeholder={target.nodeId}
                    className="flex-1 min-w-0 h-6 px-2 rounded-[3px] border text-[10.5px] focus:outline-none"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: aliasError ? 'var(--mx-crit)' : 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  />
                  <button
                    type="button"
                    onClick={handleSaveAlias}
                    className="h-6 px-2 rounded-[3px] border text-[10px] hover:opacity-90 shrink-0"
                    style={{
                      backgroundColor: 'var(--mx-surface)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  >
                    保存
                  </button>
                </div>
                {aliasError && (
                  <div className="text-[10px]" style={{ color: 'var(--mx-crit-text)' }}>
                    {aliasError}
                  </div>
                )}
              </div>
            )}

            {/* Quick Copy Actions */}
            <div
              className="pt-2 border-t space-y-1"
              style={{ borderColor: 'var(--mx-border-subtle)' }}
            >
              <button
                type="button"
                disabled={!sshCmd}
                onClick={() => sshCmd && void handleCopy('ssh', sshCmd, 'SSH 终端进入命令')}
                className="w-full h-7 px-2 rounded-[3px] border text-[10.5px] flex items-center justify-between gap-2 hover:opacity-90 disabled:opacity-45 disabled:cursor-not-allowed"
                style={{
                  backgroundColor: 'var(--mx-surface)',
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-primary)',
                }}
                title={sshCmd || '当前 SSH Host 或路径不可用'}
              >
                <span className="inline-flex items-center gap-1.5 truncate">
                  <Terminal size={11} style={{ color: 'var(--mx-accent-text)' }} />
                  <span>复制 SSH 终端进入命令</span>
                </span>
                {copiedKey === 'ssh' ? (
                  <Check size={11} style={{ color: 'var(--mx-ok-text)' }} />
                ) : (
                  <Copy size={10} style={{ color: 'var(--mx-text-tertiary)' }} />
                )}
              </button>

              <button
                type="button"
                disabled={!target.available || !target.path}
                onClick={() => void handleCopy('path', target.path, '工作区路径')}
                className="w-full h-7 px-2 rounded-[3px] border text-[10.5px] flex items-center justify-between gap-2 hover:opacity-90 disabled:opacity-45 disabled:cursor-not-allowed"
                style={{
                  backgroundColor: 'var(--mx-surface)',
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-primary)',
                }}
                title={target.path || '暂无工作区路径'}
              >
                <span className="inline-flex items-center gap-1.5 truncate">
                  <Copy size={11} style={{ color: 'var(--mx-text-secondary)' }} />
                  <span>复制工作区路径</span>
                </span>
                {copiedKey === 'path' ? (
                  <Check size={11} style={{ color: 'var(--mx-ok-text)' }} />
                ) : (
                  <Copy size={10} style={{ color: 'var(--mx-text-tertiary)' }} />
                )}
              </button>
            </div>
          </div>,
          document.body
        )}
    </div>
  );
};
