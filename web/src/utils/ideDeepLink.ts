import type { SwarmMember, SwarmSummary } from '../types/telemetry';

export type IdeId = 'vscode' | 'antigravity' | 'cursor' | 'windsurf';
export type IdeOpenMode = 'remote-ssh' | 'local-file';

export interface IdeOption {
  id: IdeId;
  label: string;
  shortLabel: string;
  scheme: IdeId;
}

export interface IdePrefs {
  ide: IdeId;
  mode: IdeOpenMode;
  sshHostAliases: Record<string, string>;
}

export type IdeWorkspaceTargetKind = 'worktree' | 'repo' | 'repo_fallback' | 'unavailable';

export interface IdeWorkspaceTarget {
  available: boolean;
  nodeId: string;
  path: string;
  kind: IdeWorkspaceTargetKind;
  label: string;
  hint?: string;
}

export type IdeDeepLinkResult =
  | {
      ok: true;
      uri: string;
      ide: IdeId;
      mode: IdeOpenMode;
      sshHost: string | null;
      normalizedPath: string;
      encodedPath: string;
      line?: number;
      column?: number;
    }
  | {
      ok: false;
      error: string;
    };

export const IDE_PREFS_STORAGE_KEY = 'mx-ide-prefs';
export const IDE_PREFS_CHANGE_EVENT = 'mx:ide-prefs-change';

export const IDE_OPTIONS: readonly IdeOption[] = [
  { id: 'vscode', label: 'VS Code', shortLabel: 'VS Code', scheme: 'vscode' },
  {
    id: 'antigravity',
    label: 'Antigravity IDE',
    shortLabel: 'Antigravity',
    scheme: 'antigravity',
  },
  { id: 'cursor', label: 'Cursor', shortLabel: 'Cursor', scheme: 'cursor' },
  { id: 'windsurf', label: 'Windsurf', shortLabel: 'Windsurf', scheme: 'windsurf' },
] as const;

export const DEFAULT_IDE_PREFS: IdePrefs = {
  ide: 'vscode',
  mode: 'remote-ssh',
  sshHostAliases: {},
};

const SSH_HOST_RE = /^[A-Za-z0-9._-]+$/;
// eslint-disable-next-line no-control-regex
const CONTROL_CHAR_RE = /[\u0000-\u001f\u007f]/;
const WINDOWS_DRIVE_ABS_RE = /^([A-Za-z]):([\\/].*)?$/;
const WINDOWS_DRIVE_PREFIX_RE = /^[A-Za-z]:/;
const URI_SCHEME_PREFIX_RE = /^[A-Za-z][A-Za-z0-9+.-]*:\/\//;
const UNIFIED_HUNK_HEADER_RE = /^@@\s+-\d+(?:,\d+)?\s+\+(\d+)(?:,(\d+))?\s+@@/;

export function getIdeOption(ide: IdeId): IdeOption {
  return IDE_OPTIONS.find((item) => item.id === ide) ?? IDE_OPTIONS[0];
}

export function isValidIdeId(value: unknown): value is IdeId {
  return value === 'vscode' || value === 'antigravity' || value === 'cursor' || value === 'windsurf';
}

export function isValidIdeOpenMode(value: unknown): value is IdeOpenMode {
  return value === 'remote-ssh' || value === 'local-file';
}

/**
 * Strictly validates SSH host alias / hostname.
 * Rejects any character outside [A-Za-z0-9._-], leading '-' (SSH option injection),
 * and bare '.' / '..'.
 */
export function isValidSshHost(host: unknown): host is string {
  if (typeof host !== 'string' || host.length === 0) return false;
  if (!SSH_HOST_RE.test(host)) return false;
  if (host.startsWith('-')) return false;
  if (host === '.' || host === '..') return false;
  return true;
}

export function loadIdePrefs(): IdePrefs {
  if (typeof window === 'undefined' || !window.localStorage) {
    return { ide: DEFAULT_IDE_PREFS.ide, mode: DEFAULT_IDE_PREFS.mode, sshHostAliases: {} };
  }
  try {
    const raw = window.localStorage.getItem(IDE_PREFS_STORAGE_KEY);
    if (!raw) {
      return { ide: DEFAULT_IDE_PREFS.ide, mode: DEFAULT_IDE_PREFS.mode, sshHostAliases: {} };
    }
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') {
      return { ide: DEFAULT_IDE_PREFS.ide, mode: DEFAULT_IDE_PREFS.mode, sshHostAliases: {} };
    }
    const obj = parsed as Record<string, unknown>;
    const ide: IdeId = isValidIdeId(obj.ide) ? obj.ide : DEFAULT_IDE_PREFS.ide;
    const mode: IdeOpenMode = isValidIdeOpenMode(obj.mode) ? obj.mode : DEFAULT_IDE_PREFS.mode;
    const sshHostAliases: Record<string, string> = {};
    if (obj.sshHostAliases && typeof obj.sshHostAliases === 'object' && !Array.isArray(obj.sshHostAliases)) {
      for (const [k, v] of Object.entries(obj.sshHostAliases as Record<string, unknown>)) {
        if (k && typeof v === 'string' && isValidSshHost(v)) {
          sshHostAliases[k] = v;
        }
      }
    }
    return { ide, mode, sshHostAliases };
  } catch {
    return { ide: DEFAULT_IDE_PREFS.ide, mode: DEFAULT_IDE_PREFS.mode, sshHostAliases: {} };
  }
}

export function saveIdePrefs(next: IdePrefs): IdePrefs {
  const sanitizedAliases: Record<string, string> = {};
  for (const [k, v] of Object.entries(next.sshHostAliases || {})) {
    const key = k.trim();
    if (key && isValidSshHost(v)) {
      sanitizedAliases[key] = v;
    }
  }
  const normalized: IdePrefs = {
    ide: isValidIdeId(next.ide) ? next.ide : DEFAULT_IDE_PREFS.ide,
    mode: isValidIdeOpenMode(next.mode) ? next.mode : DEFAULT_IDE_PREFS.mode,
    sshHostAliases: sanitizedAliases,
  };
  if (typeof window !== 'undefined') {
    try {
      window.localStorage?.setItem(IDE_PREFS_STORAGE_KEY, JSON.stringify(normalized));
    } catch {
      // Ignore storage quota / privacy mode errors
    }
    try {
      window.dispatchEvent(new CustomEvent<IdePrefs>(IDE_PREFS_CHANGE_EVENT, { detail: normalized }));
    } catch {
      // Ignore environments without CustomEvent
    }
  }
  return normalized;
}

export function resolveSshHost(nodeId: string, prefs?: Pick<IdePrefs, 'sshHostAliases'> | null): string {
  const key = nodeId || '';
  const alias = key && prefs?.sshHostAliases ? prefs.sshHostAliases[key] : undefined;
  if (typeof alias === 'string' && alias.length > 0) {
    return alias;
  }
  return key;
}

export interface NormalizedIdePath {
  isWindowsDrive: boolean;
  /** Normalized display path using native separator style ('/' for POSIX, '\\' for Windows). */
  displayPath: string;
  /** Normalized slash path suitable for IDE URI (e.g. '/y:/kaggle' or '/home/dev/repo'). */
  uriPath: string;
  /** Segment-wise encodeURIComponent URI path preserving '/' and Windows drive ':'. */
  encodedPath: string;
}

/**
 * Normalizes and validates an absolute POSIX or Windows drive path for IDE URI generation.
 */
export function normalizeIdePath(rawPath: string): NormalizedIdePath | null {
  if (typeof rawPath !== 'string') return null;
  if (rawPath.length === 0 || rawPath.trim().length === 0) return null;
  if (CONTROL_CHAR_RE.test(rawPath)) return null;

  const trimmed = rawPath.trim();
  const winMatch = WINDOWS_DRIVE_ABS_RE.exec(trimmed);
  if (winMatch) {
    const drive = `${winMatch[1]}:`;
    const restRaw = (winMatch[2] || '').replace(/\\/g, '/');
    const rawSegments = restRaw.split('/');
    const segments: string[] = [];
    for (const seg of rawSegments) {
      if (seg === '' || seg === '.') continue;
      if (seg === '..') return null;
      segments.push(seg);
    }
    const suffix = segments.join('/');
    const uriPath = suffix ? `/${drive}/${suffix}` : `/${drive}/`;
    const encodedPath = suffix
      ? `/${drive}/${segments.map((s) => encodeURIComponent(s)).join('/')}`
      : `/${drive}/`;
    const displayPath = suffix ? `${drive}\\${segments.join('\\')}` : `${drive}\\`;
    return {
      isWindowsDrive: true,
      displayPath,
      uriPath,
      encodedPath,
    };
  }

  if (trimmed.startsWith('/')) {
    const rawSegments = trimmed.split('/');
    const segments: string[] = [];
    for (const seg of rawSegments) {
      if (seg === '' || seg === '.') continue;
      if (seg === '..') return null;
      segments.push(seg);
    }
    const suffix = segments.join('/');
    const uriPath = suffix ? `/${suffix}` : '/';
    const encodedPath = suffix
      ? `/${segments.map((s) => encodeURIComponent(s)).join('/')}`
      : '/';
    return {
      isWindowsDrive: false,
      displayPath: uriPath,
      uriPath,
      encodedPath,
    };
  }

  return null;
}

/**
 * Validates and safely joins a repository-relative path onto an absolute base path.
 * Rejects empty strings, control characters / NUL, absolute paths, drive prefixes,
 * URI schemes, and '..' directory traversal segments.
 */
export function joinSafeRelativePath(basePath: string, relativePath: string): string | null {
  const normBase = normalizeIdePath(basePath);
  if (!normBase) return null;
  if (typeof relativePath !== 'string') return null;
  if (relativePath.length === 0 || relativePath.trim().length === 0) return null;
  if (CONTROL_CHAR_RE.test(relativePath)) return null;

  const candidate = relativePath.trim();
  if (candidate.startsWith('/') || candidate.startsWith('\\')) return null;
  if (WINDOWS_DRIVE_PREFIX_RE.test(candidate)) return null;
  if (URI_SCHEME_PREFIX_RE.test(candidate)) return null;

  const rawSegments = candidate.replace(/\\/g, '/').split('/');
  const segments: string[] = [];
  for (const seg of rawSegments) {
    if (seg === '' || seg === '.') continue;
    if (seg === '..') return null;
    segments.push(seg);
  }
  if (segments.length === 0) return null;

  if (normBase.isWindowsDrive) {
    const sep = normBase.displayPath.endsWith('\\') ? '' : '\\';
    return `${normBase.displayPath}${sep}${segments.join('\\')}`;
  }
  const sep = normBase.displayPath.endsWith('/') ? '' : '/';
  return `${normBase.displayPath}${sep}${segments.join('/')}`;
}

export function buildIdeWorkspaceDeepLink(
  targetPath: string,
  nodeId: string,
  prefs?: Partial<IdePrefs> | null
): IdeDeepLinkResult {
  const ide: IdeId = prefs?.ide && isValidIdeId(prefs.ide) ? prefs.ide : DEFAULT_IDE_PREFS.ide;
  const mode: IdeOpenMode =
    prefs?.mode && isValidIdeOpenMode(prefs.mode) ? prefs.mode : DEFAULT_IDE_PREFS.mode;
  const opt = getIdeOption(ide);
  const norm = normalizeIdePath(targetPath);
  if (!norm) {
    return { ok: false, error: `工作区路径不合法，无法生成 IDE 深链：${targetPath || '(空)'}` };
  }

  if (mode === 'local-file') {
    return {
      ok: true,
      uri: `${opt.scheme}://file${norm.encodedPath}`,
      ide,
      mode,
      sshHost: null,
      normalizedPath: norm.uriPath,
      encodedPath: norm.encodedPath,
    };
  }

  const sshHost = resolveSshHost(nodeId, { sshHostAliases: prefs?.sshHostAliases || {} });
  if (!isValidSshHost(sshHost)) {
    return {
      ok: false,
      error: `SSH Host 别名非法（仅允许字母、数字、.、_、- 且不能以 - 开头）：${sshHost || '(空)'}`,
    };
  }

  return {
    ok: true,
    uri: `${opt.scheme}://vscode-remote/ssh-remote+${sshHost}${norm.encodedPath}`,
    ide,
    mode,
    sshHost,
    normalizedPath: norm.uriPath,
    encodedPath: norm.encodedPath,
  };
}

export function buildIdeFileDeepLink(
  basePath: string,
  relativeFilePath: string,
  nodeId: string,
  line = 1,
  prefs?: Partial<IdePrefs> | null,
  column = 1
): IdeDeepLinkResult {
  const fullPath = joinSafeRelativePath(basePath, relativeFilePath);
  if (!fullPath) {
    return {
      ok: false,
      error: `文件路径不合法或包含越界段，已拦截深链生成：${relativeFilePath || '(空)'}`,
    };
  }
  const safeLine = Number.isFinite(line) && line >= 1 ? Math.floor(line) : 1;
  const safeCol = Number.isFinite(column) && column >= 1 ? Math.floor(column) : 1;
  const baseRes = buildIdeWorkspaceDeepLink(fullPath, nodeId, prefs);
  if (!baseRes.ok) return baseRes;
  return {
    ...baseRes,
    uri: `${baseRes.uri}:${safeLine}:${safeCol}`,
    line: safeLine,
    column: safeCol,
  };
}

/**
 * Extracts the starting target line (+startLine) from the first unified diff hunk header.
 * Defaults to 1 when no hunk header is present or when startLine < 1 (e.g. pure deletion +0,0).
 */
export function extractFirstChangedLine(diffLines: readonly string[]): number {
  if (!Array.isArray(diffLines)) return 1;
  for (const line of diffLines) {
    if (typeof line !== 'string') continue;
    const m = UNIFIED_HUNK_HEADER_RE.exec(line);
    if (m) {
      const parsed = Number.parseInt(m[1], 10);
      return Number.isFinite(parsed) && parsed >= 1 ? parsed : 1;
    }
  }
  return 1;
}

/**
 * Resolves the safe, lifecycle-aware workspace target for a swarm member.
 * - Live swarm (active/paused) + non-killed member + non-empty worktree_path => member worktree on member.node_id.
 * - Reclaimed worktree (member killed or swarm completed/archived) => fall back to repo_root on swarm.home_node.
 * - Inherit / no worktree_path => repo_root on swarm.home_node (never mis-bind home_node's repo_root to a remote node_id).
 */
export function resolveMemberWorkspaceTarget(
  member: Pick<SwarmMember, 'node_id' | 'workspace_mode' | 'worktree_path' | 'state'>,
  swarm?: Pick<SwarmSummary, 'status' | 'repo_root' | 'home_node'> | null
): IdeWorkspaceTarget {
  const worktreePath = (member.worktree_path || '').trim();
  const repoRoot = (swarm?.repo_root || '').trim();
  const homeNode = (swarm?.home_node || '').trim() || member.node_id;
  const isSwarmLive = swarm ? swarm.status === 'active' || swarm.status === 'paused' : false;
  const isSwarmClosed = swarm ? swarm.status === 'completed' || swarm.status === 'archived' : false;

  if (isSwarmLive && member.state !== 'killed' && worktreePath) {
    return {
      available: true,
      nodeId: member.node_id,
      path: worktreePath,
      kind: 'worktree',
      label: '打开 Worktree',
    };
  }

  if (member.workspace_mode === 'worktree' && (member.state === 'killed' || isSwarmClosed)) {
    if (repoRoot) {
      return {
        available: true,
        nodeId: homeNode,
        path: repoRoot,
        kind: 'repo_fallback',
        label: '打开主仓',
        hint: '临时 Worktree 已回收，改为打开集成主仓',
      };
    }
    return {
      available: false,
      nodeId: homeNode,
      path: '',
      kind: 'unavailable',
      label: '不可用',
      hint: '临时 Worktree 已回收且未配置主仓路径',
    };
  }

  if (!worktreePath) {
    if (repoRoot) {
      return {
        available: true,
        nodeId: homeNode,
        path: repoRoot,
        kind: 'repo',
        label: '打开主仓',
      };
    }
    return {
      available: false,
      nodeId: homeNode,
      path: '',
      kind: 'unavailable',
      label: '不可用',
      hint: '未配置工作区或主仓路径',
    };
  }

  if (repoRoot) {
    return {
      available: true,
      nodeId: homeNode,
      path: repoRoot,
      kind: 'repo_fallback',
      label: '打开主仓',
      hint: isSwarmClosed
        ? '工作群已结项，改为打开集成主仓'
        : member.state === 'killed'
        ? '成员已退役，改为打开集成主仓'
        : '改为打开集成主仓',
    };
  }

  return {
    available: false,
    nodeId: member.node_id,
    path: '',
    kind: 'unavailable',
    label: '不可用',
    hint: '缺少工作群上下文或主仓路径',
  };
}

export function resolveSwarmRepoTarget(
  swarm?: Pick<SwarmSummary, 'repo_root' | 'home_node'> | null
): IdeWorkspaceTarget {
  const repoRoot = (swarm?.repo_root || '').trim();
  const homeNode = (swarm?.home_node || '').trim();
  if (!repoRoot || !homeNode) {
    return {
      available: false,
      nodeId: homeNode,
      path: '',
      kind: 'unavailable',
      label: '不可用',
      hint: '未配置主场节点或仓库路径',
    };
  }
  return {
    available: true,
    nodeId: homeNode,
    path: repoRoot,
    kind: 'repo',
    label: '打开主仓',
  };
}

/**
 * Unquotes and decodes a Git diff path token (handling C-quoted UTF-8 octal escapes
 * like `"b/\\344\\270\\255\\346\\226\\207.ts"\\t2026-...` and unquoted space paths with trailing TAB `b/foo bar.ts\\t`).
 */
export function decodeGitDiffPath(
  rawToken: string,
  options?: { stripDiffPrefix?: boolean }
): string {
  if (typeof rawToken !== 'string') return '';
  let s = rawToken.replace(/\r$/, '');
  if (!s) return '';
  const stripDiffPrefix = options?.stripDiffPrefix ?? true;

  let decoded = '';
  if (s.startsWith('"')) {
    const bytes: number[] = [];
    const utf8 = new TextDecoder('utf-8', { fatal: false });
    const flushBytes = () => {
      if (bytes.length > 0) {
        decoded += utf8.decode(new Uint8Array(bytes));
        bytes.length = 0;
      }
    };
    let i = 1;
    let closed = false;
    while (i < s.length) {
      const ch = s[i];
      if (ch === '"') {
        flushBytes();
        closed = true;
        break;
      }
      if (ch === '\\' && i + 1 < s.length) {
        const next = s[i + 1];
        if (
          next >= '0' &&
          next <= '3' &&
          i + 3 < s.length &&
          s[i + 2] >= '0' &&
          s[i + 2] <= '7' &&
          s[i + 3] >= '0' &&
          s[i + 3] <= '7'
        ) {
          bytes.push(Number.parseInt(s.slice(i + 1, i + 4), 8));
          i += 4;
          continue;
        }
        flushBytes();
        switch (next) {
          case 'a':
            decoded += '\x07';
            break;
          case 'b':
            decoded += '\b';
            break;
          case 'f':
            decoded += '\f';
            break;
          case 'n':
            decoded += '\n';
            break;
          case 'r':
            decoded += '\r';
            break;
          case 't':
            decoded += '\t';
            break;
          case 'v':
            decoded += '\v';
            break;
          case '\\':
            decoded += '\\';
            break;
          case '"':
            decoded += '"';
            break;
          default:
            decoded += next;
            break;
        }
        i += 2;
        continue;
      }
      flushBytes();
      decoded += ch;
      i += 1;
    }
    flushBytes();
    if (!closed) {
      decoded = s;
    }
  } else {
    // Unquoted Git header lines append a literal TAB (optionally followed by timestamp) when paths contain spaces
    const tabIdx = s.indexOf('\t');
    decoded = tabIdx >= 0 ? s.slice(0, tabIdx) : s;
  }

  if (decoded === '/dev/null') return '/dev/null';
  if (stripDiffPrefix && (decoded.startsWith('b/') || decoded.startsWith('a/'))) {
    return decoded.slice(2);
  }
  return decoded;
}

/**
 * Extracts `{ aPath, bPath }` from a `diff --git ...` header line, supporting
 * C-quoted octal paths as well as unquoted paths containing spaces.
 */
export function parseGitDiffHeaderPaths(diffGitLine: string): { aPath: string; bPath: string } | null {
  if (typeof diffGitLine !== 'string' || !diffGitLine.startsWith('diff --git ')) {
    return null;
  }
  const rest = diffGitLine.slice('diff --git '.length).replace(/\r$/, '');
  if (!rest) return null;

  // Quoted first token(s): `diff --git "a/..." "b/..."` or mixed quote
  if (rest.startsWith('"') || rest.includes(' "')) {
    const tokens: string[] = [];
    let idx = 0;
    while (idx < rest.length && tokens.length < 2) {
      while (idx < rest.length && rest[idx] === ' ') idx++;
      if (idx >= rest.length) break;
      if (rest[idx] === '"') {
        let end = idx + 1;
        while (end < rest.length) {
          if (rest[end] === '\\') {
            end += 2;
            continue;
          }
          if (rest[end] === '"') {
            end += 1;
            break;
          }
          end += 1;
        }
        tokens.push(rest.slice(idx, end));
        idx = end;
      } else {
        const nextQuoteSep = rest.indexOf(' "', idx);
        const end = nextQuoteSep >= 0 ? nextQuoteSep : rest.length;
        tokens.push(rest.slice(idx, end));
        idx = end;
      }
    }
    if (tokens.length === 2) {
      return {
        aPath: decodeGitDiffPath(tokens[0]),
        bPath: decodeGitDiffPath(tokens[1]),
      };
    }
  }

  // Unquoted symmetric case: `diff --git a/<same path with spaces> b/<same path with spaces>`
  if (rest.startsWith('a/') && rest.length >= 5 && (rest.length - 5) % 2 === 0) {
    const candidateLen = (rest.length - 5) / 2;
    const first = rest.slice(2, 2 + candidateLen);
    const mid = rest.slice(2 + candidateLen, 2 + candidateLen + 3);
    const second = rest.slice(2 + candidateLen + 3);
    if (mid === ' b/' && first === second && first.length > 0) {
      return {
        aPath: decodeGitDiffPath(`a/${first}`),
        bPath: decodeGitDiffPath(`b/${second}`),
      };
    }
  }

  // General unquoted split on ` b/`
  const splitIdx = rest.lastIndexOf(' b/');
  if (rest.startsWith('a/') && splitIdx > 1) {
    return {
      aPath: decodeGitDiffPath(rest.slice(0, splitIdx)),
      bPath: decodeGitDiffPath(rest.slice(splitIdx + 1)),
    };
  }
  return null;
}

/**
 * Escapes a POSIX path for safe placement inside:
 *   ssh -t <sshHost> "cd '<escaped>' && exec \$SHELL -l"
 * Outer double quotes evaluate \, ", $, ` in the local shell; inner single quotes
 * protect everything except ' on the remote shell.
 */
function escapePosixForDoubleQuotedSingleQuotedCd(path: string): string {
  return path
    .replace(/\\/g, '\\\\')
    .replace(/"/g, '\\"')
    .replace(/\$/g, '\\$')
    .replace(/`/g, '\\`')
    .replace(/'/g, "'\\''");
}

/**
 * Builds a copy-ready SSH terminal command to jump directly into targetPath.
 */
export function buildSshTerminalCommand(sshHost: string, targetPath: string): string | null {
  if (!isValidSshHost(sshHost)) return null;
  const norm = normalizeIdePath(targetPath);
  if (!norm) return null;

  if (norm.isWindowsDrive) {
    // Disallow quotes, single quotes, cmd.exe %VAR% / !VAR! expansion, or shell metachars that cannot be literally preserved across both local Bash and PowerShell
    if (/["'%!&|^<>]/.test(norm.displayPath)) {
      return null;
    }
    // Single-quote the entire remote command argument so local Bash/Zsh/PowerShell never expands $VAR, `cmd`, or trailing drive backslash (e.g. D:\)
    return `ssh -t ${sshHost} 'cd /d "${norm.displayPath}" && cmd'`;
  }

  const escaped = escapePosixForDoubleQuotedSingleQuotedCd(norm.uriPath);
  return `ssh -t ${sshHost} "cd '${escaped}' && exec \\$SHELL -l"`;
}

export function launchIdeUri(uri: string): void {
  if (typeof document === 'undefined') return;
  const a = document.createElement('a');
  a.href = uri;
  a.style.display = 'none';
  a.rel = 'noopener noreferrer';
  document.body.appendChild(a);
  a.click();
  a.remove();
}
