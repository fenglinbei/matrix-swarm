import type {
  SwarmCoordinatorPresence,
  SwarmDetailResponse,
  SwarmMember,
  SwarmMessage,
} from '../../types/telemetry';

/* ============================================================================
 * Matrix Swarm Visual Analytics & Causal Storyline Engine
 * Pure deterministic data layer powering:
 *  - Module A: Interactive SVG Directed Collaboration Topology (SwarmTopologyGraph)
 *  - Module B: Multi-Swimlane Process Sequence Timeline (SwarmSwimlaneTimeline)
 *  - Module C: Human-Readable Executive Banner, Phase Scrubber, Round Accordions & Evidence Pills
 * ========================================================================== */

export type SwarmVisualViewMode = 'cockpit' | 'timeline' | 'kanban';

export type SwarmSemanticVerdict =
  | 'go'
  | 'no-go'
  | 'closeout'
  | 'done'
  | 'merged'
  | 'checkpoint'
  | 'dispatch'
  | 'epoch'
  | 'alert'
  | 'stall'
  | 'system'
  | 'discussion';

export type SwarmTopologyTier = 0 | 1 | 2;

export type SwarmMemberDisplayStatus =
  | 'working'
  | 'blocked'
  | 'waiting'
  | 'merged'
  | 'completed'
  | 'retired'
  | 'external';

export interface SwarmEvidenceChip {
  kind: 'commit' | 'sha256' | 'test' | 'file';
  label: string;
  copyValue: string;
}

export interface SwarmEnrichedMessage {
  raw: SwarmMessage;
  seq: number;
  author: string;
  targets: string[];
  isBroadcast: boolean;
  inferredTargetFromRef: boolean;
  isStall: boolean;
  isSystem: boolean;
  verdict: SwarmSemanticVerdict;
  verdictLabel: string;
  headline: string;
  evidence: SwarmEvidenceChip[];
  phaseIndex: number;
}

export interface SwarmTopologyNode {
  name: string;
  member: SwarmMember;
  tier: SwarmTopologyTier;
  nodeId: string;
  driver: string;
  role: string;
  modelFamily: string;
  modelShort: string;
  displayStatus: SwarmMemberDisplayStatus;
  displayStatusLabel: string;
  historicalNote?: string | null;
  quotaPct: number | null;
  showQuotaAlarm: boolean;
  sentCount: number;
  receivedCount: number;
  lastPostSeq: number | null;
  lastVerdict: SwarmSemanticVerdict | null;
  holdsBaton: boolean;
  hasDiff: boolean;
  insertions: number;
  deletions: number;
  filesCount: number;
  mergedCommit?: string | null;
}

export interface SwarmTopologyEdge {
  id: string;
  from: string;
  to: string;
  count: number;
  lastSeq: number;
  lastVerdict: SwarmSemanticVerdict;
  lastVerdictLabel: string;
  lastHeadline: string;
  isLatestHop: boolean;
  isActiveFlow: boolean;
  seqs: number[];
}

export interface SwarmBatonSummary {
  state: 'working' | 'attention' | 'awaiting_coordinator' | 'completed' | 'quiescent';
  holders: string[];
  headline: string;
  refSeq: number | null;
}

export interface SwarmTopologyGraphModel {
  isCompletedSwarm: boolean;
  nodes: SwarmTopologyNode[];
  tiers: [SwarmTopologyNode[], SwarmTopologyNode[], SwarmTopologyNode[]];
  edges: SwarmTopologyEdge[];
  hostZones: string[];
  baton: SwarmBatonSummary;
  retiredHiddenCount: number;
}

export interface SwarmPhaseSegment {
  index: number;
  label: string;
  title: string;
  startSeq: number;
  endSeq: number;
  postCount: number;
  milestoneSeq: number | null;
  verdict: SwarmSemanticVerdict;
  participants: string[];
}

export interface SwarmExecutiveSummary {
  isCompleted: boolean;
  goalHeadline: string;
  goalSeq: number | null;
  latestMilestoneSeq: number | null;
  latestMilestoneAuthor: string | null;
  latestMilestoneVerdict: SwarmSemanticVerdict | null;
  latestMilestoneHeadline: string | null;
  baton: SwarmBatonSummary;
  phases: SwarmPhaseSegment[];
  activePhaseIndex: number;
  recommendedLandingSeq: number | null;
  pendingDiffMembers: string[];
  blockedMembers: string[];
}

export type SwarmStreamBlock =
  | {
      kind: 'single';
      id: string;
      item: SwarmEnrichedMessage;
    }
  | {
      kind: 'round';
      id: string;
      phaseIndex: number;
      title: string;
      startSeq: number;
      endSeq: number;
      items: SwarmEnrichedMessage[];
      participants: string[];
      outcomeVerdict: SwarmSemanticVerdict;
      outcomeLabel: string;
      outcomeHeadline: string;
    };

export interface SwarmPairFilter {
  a: string;
  b: string;
}

/* ============================================================================
 * Helpers
 * ========================================================================== */

const VERDICT_LABELS: Record<SwarmSemanticVerdict, string> = {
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

export function verdictToneStyle(verdict: SwarmSemanticVerdict): {
  color: string;
  bg: string;
  border: string;
} {
  switch (verdict) {
    case 'go':
    case 'closeout':
    case 'done':
    case 'merged':
      return {
        color: 'var(--mx-ok-text)',
        bg: 'var(--mx-ok-tint)',
        border: 'rgb(var(--mx-ok-rgb) / 0.40)',
      };
    case 'no-go':
    case 'alert':
    case 'stall':
      return {
        color: 'var(--mx-warn-text)',
        bg: 'var(--mx-warn-tint)',
        border: 'rgb(var(--mx-warn-rgb) / 0.42)',
      };
    case 'checkpoint':
    case 'dispatch':
    case 'epoch':
      return {
        color: 'var(--mx-accent-text)',
        bg: 'var(--mx-accent-tint)',
        border: 'rgb(var(--mx-accent-rgb) / 0.38)',
      };
    default:
      return {
        color: 'var(--mx-text-secondary)',
        bg: 'var(--mx-surface-inset)',
        border: 'var(--mx-border-default)',
      };
  }
}

export function shortenModelSlug(providerModel: string, fallbackKind = ''): string {
  const raw = (providerModel || fallbackKind || '').trim();
  if (!raw) return 'agent';
  const slug = raw.includes('/') ? raw.split('/').slice(1).join('/') : raw;
  return slug
    .replace(/^gemini-4-/, 'g4-')
    .replace(/^gemini-/, 'g-')
    .replace(/^claude-opus-/, 'opus-')
    .replace(/^gpt-6\.3-/, '6.3-');
}

function compactLongHexInText(text: string): string {
  return text.replace(/\b([0-9a-f]{16,64})\b/gi, (m) => `${m.slice(0, 8)}…`);
}

export function extractHumanHeadline(body: string, maxLen = 108): string {
  const raw = (body || '').trim();
  if (!raw) return '（空消息）';

  const lines = raw
    .split('\n')
    .map((ln) => ln.trim())
    .filter((ln) => ln.length > 0 && !ln.startsWith('```') && !/^\|?[\s:-]+\|/.test(ln));

  let candidate = lines[0] || raw;
  // Strip markdown heading prefixes, leading tags, and leading @mentions
  candidate = candidate
    .replace(/^#{1,4}\s+/, '')
    .replace(/^(?:@[a-z0-9][a-z0-9_-]{0,23}\s+)+/gi, '')
    .replace(/^\[(?:checkpoint|done|merged|epoch|stall|quota|blocked|out-of-scope|backlog)\]\s*/i, '')
    .replace(/^(?:@[a-z0-9][a-z0-9_-]{0,23}\s+)+/gi, '')
    .replace(/\*\*([^*]+)\*\*/g, '$1')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/\s+/g, ' ')
    .trim();

  // If line 1 became too short (e.g. just "#223"), append line 2
  if (candidate.length < 10 && lines.length > 1) {
    const second = lines[1]
      .replace(/^#{1,4}\s+/, '')
      .replace(/^[-*]\s+/, '')
      .replace(/\*\*([^*]+)\*\*/g, '$1')
      .replace(/`([^`]+)`/g, '$1')
      .trim();
    if (second) {
      candidate = candidate ? `${candidate} · ${second}` : second;
    }
  }

  candidate = compactLongHexInText(candidate);
  if (candidate.length > maxLen) {
    return `${candidate.slice(0, maxLen).trimEnd()}…`;
  }
  return candidate || '（详见正文）';
}

export function extractEvidenceChips(body: string): SwarmEvidenceChip[] {
  const txt = body || '';
  if (!txt) return [];
  const chips: SwarmEvidenceChip[] = [];
  const seen = new Set<string>();

  const pushChip = (kind: SwarmEvidenceChip['kind'], label: string, copyValue: string) => {
    const key = `${kind}:${copyValue}`;
    if (seen.has(key)) return;
    seen.add(key);
    chips.push({ kind, label, copyValue });
  };

  // 1. Test / verification metrics
  const testPatterns = [
    /\b\d+\s+passed\b/gi,
    /\btests\s+\d+\s*\/\s*pass\s+\d+(?:\s*\/\s*fail\s+\d+)?/gi,
    /\b\d+\s*\/\s*\d+\s*(?:OK\b|pass\b|通过)/gi,
    /\bcheck-vote\s*(?:均\s*)?\d+\/\d+/gi,
  ];
  let testCount = 0;
  for (const re of testPatterns) {
    let m: RegExpExecArray | null;
    while ((m = re.exec(txt)) !== null && testCount < 3) {
      const val = m[0].replace(/\s+/g, ' ').trim();
      pushChip('test', `✓ ${val}`, val);
      testCount++;
    }
  }

  // 2. Commit SHAs (explicit HEAD= / Commit / 合入 / 基线 or range a1b2c3d..e4f5a6b; linear-time O(N), never truncates 64-hex SHA-256)
  const commitPatterns = [
    /(?<![0-9a-f])([0-9a-f]{7,10})\.\.([0-9a-f]{7,10})(?![0-9a-f])/gi,
    /(?:(?<![a-z0-9_])(?:HEAD|Commit(?:[ \t]+SHA)?)|合入|基线)(?:[ \t]*[=:：][ \t]*|[ \t]+)`?([0-9a-f]{7,40})(?![0-9a-f])`?/gi,
  ];
  let commitCount = 0;
  for (const re of commitPatterns) {
    let m: RegExpExecArray | null;
    while ((m = re.exec(txt)) !== null && commitCount < 3) {
      if (m[2]) {
        const range = `${m[1].slice(0, 7)}..${m[2].slice(0, 7)}`;
        pushChip('commit', range, `${m[1]}..${m[2]}`);
        commitCount++;
      } else if (m[1]) {
        pushChip('commit', `git:${m[1].slice(0, 7)}`, m[1]);
        commitCount++;
      }
    }
  }

  // 3. 64-char SHA-256 fingerprints
  const shaRe = /\b([0-9a-f]{64})\b/gi;
  let shaMatch: RegExpExecArray | null;
  let shaCount = 0;
  while ((shaMatch = shaRe.exec(txt)) !== null && shaCount < 2) {
    const h = shaMatch[1];
    pushChip('sha256', `sha256:${h.slice(0, 8)}…`, h);
    shaCount++;
  }

  // 4. Referenced repository file paths
  const fileRe =
    /(?:^|[\s`('"([：])((?:[a-zA-Z0-9_.-]+\/)+[a-zA-Z0-9_.-]+\.(?:ts|tsx|js|mjs|py|rs|md|json|css|html|sh|toml))\b/g;
  let fMatch: RegExpExecArray | null;
  let fileCount = 0;
  while ((fMatch = fileRe.exec(txt)) !== null && fileCount < 4) {
    const fp = fMatch[1];
    if (fp.includes('://') || fp.startsWith('node_modules/')) continue;
    const base = fp.split('/').slice(-2).join('/');
    pushChip('file', base, fp);
    fileCount++;
  }

  return chips;
}

function stripInstructionAndHistoricalVerdictNoise(text: string): string {
  return (
    text
      // Remove fenced and inline code so code/identifier references never trigger GO/NO-GO
      .replace(/```[\s\S]*?```/g, ' ')
      .replace(/`[^`\n]+`/g, ' ')
      // Remove dual-option instructional phrases ("GO 或 NO-GO", "GO/NO-GO", "GO vs NO-GO")
      .replace(/\bGO[ \t]{0,4}(?:\/|／|\||或|or|与|and|vs\.?|还是)[ \t]{0,4}NO[-\s]?GO\b/gi, ' ')
      .replace(/\bNO[-\s]?GO[ \t]{0,4}(?:\/|／|\||或|or|与|and|vs\.?|还是)[ \t]{0,4}GO\b/gi, ' ')
      // Remove quoted meta references ("「GO」", "“NO-GO”")
      .replace(/[「“"'][^」”"'\n]{0,20}\b(?:GO|NO[-\s]?GO)\b[^」”"'\n]{0,20}[」”"']/gi, ' ')
      // Remove explicitly resolved historical NO-GO references (bounded quantifiers -> strict O(N))
      .replace(
        /(?:(?:前轮|上一?轮|首轮|旧|此前|之前|原|历史|#[0-9]+)[ \t]{0,4}(?:的[ \t]{0,4})?)?NO[-\s]?GO[ \t]{0,4}(?:(?:均|皆)?已[ \t]{0,2}(?:全部|全数|悉数|完全)?|全部)[ \t]{0,4}(?:解决|修复|闭环|消除|解除|通过)/gi,
        ' '
      )
      .replace(
        /(?:已解决|已修复|已闭环|已消除|已解除|解决了|修复了|闭环了)[ \t]{0,4}(?:(?:前轮|上一?轮|首轮|旧|此前|之前|原|历史|#[0-9]+)[ \t]{0,4}(?:的[ \t]{0,4})?)?NO[-\s]?GO/gi,
        ' '
      )
      // Remove invalidated / historical GO references ("前轮 GO 作废", "推翻上轮结论 GO", "上轮结论 GO")
      .replace(
        /(?:推翻|撤回|撤销|否定|取消|作废|取代|覆盖)[ \t]{0,4}(?:了?[ \t]{0,2})?(?:(?:前轮|上一?轮|首轮|旧|此前|之前|原|历史)[ \t]{0,4})?(?:的[ \t]{0,2})?(?:结论|裁决|结果|评审|判定)?[ \t:：，,为是]{0,4}(?:V\d+[ \t]{1,4})?GO\b/gi,
        ' '
      )
      .replace(/\b(?:V\d+[ \t]{1,4})?GO[ \t]{0,4}(?:作废|撤回|失效|取消|不成立|已作废|被推翻)/gi, ' ')
      .replace(
        /(?:前轮|上一?轮|首轮|旧|此前|之前|原|历史)[ \t]{0,4}(?:的[ \t]{0,2})?(?:(?:结论|裁决|结果|评审|判定)[ \t:：，,为是]{0,4})?(?:V\d+[ \t]{1,4})?GO\b/gi,
        ' '
      )
      // Remove conditional / noun meta uses of GO ("不满足 GO 条件", "GO 门槛", "GO 标准")
      .replace(/\bGO[ \t]{0,4}(?:条件|标准|门槛|门禁|要求|准则|规则)/gi, ' ')
  );
}

function computeActiveBlockingSignal(baseBody: string): boolean {
  // Clean negated or already-resolved blocker clauses on an isolated copy ONLY, never touching GO/NO-GO tokens in baseBody
  const blockerScan = baseBody
    .replace(
      /(?:未|不|无|零|没有|并未|并非|尚未|还未|已无|绝无|毫无)[ \t]{0,2}(?:发现|存在|见|检出|命中|复现|出现|剩余)?[ \t]{0,2}(?:任何[ \t]{0,2})?(?:[^。\n；;，,·:：—\-]{0,18}?)?(?:阻断(?:合入)?|阻塞|P0\b|P1\b)/gi,
      ' '
    )
    .replace(
      /(?:(?:前轮|上一?轮|首轮|旧|此前|之前|原|历史)[ \t]{0,4})?(?:发现|存在|遗留|指出|上报)?(?:的[ \t]{0,2})?[^。\n；;，,·:：—\-]{0,16}?(?:阻断(?:合入)?|阻塞|P0\b|P1\b)[^。\n；;，,·:：—\-]{0,12}?(?:(?:均|皆)?已[ \t]{0,2}(?:全部|全数|完全)?|全部)[ \t]{0,4}(?:解决|修复|闭环|消除|解除|通过)/gi,
      ' '
    );

  return (
    /(?<!不|未|无|零|没|非)(?:阻断合入|暂缓合入|不予通过|退回修改)/.test(blockerScan) ||
    /(?<!不|未|无|零|没|非|前轮|上轮|上一轮|首轮|此前|之前|旧|原|历史)(?:仍有|尚有|还有|存在|发现)[ \t]{0,4}(?!无|零)[^。\n；;，,·:：—\-]{0,16}?(?:阻断(?:合入)?)/i.test(
      blockerScan
    )
  );
}

const NEGATED_GO_RE =
  /(?:不|未|勿|莫|别|非|无|尚不|尚未|还不|还未|暂不|仍不|仍未|无法|不能|不可|难以|未达|没法)(?:[ \t]{0,4}(?:满足|达到|符合|具备|通过|构成|能|可|予|给|给出|算|达|准|宜|应|得))?[ \t]{0,4}GO\b/gi;

const NEGATED_PASS_RE =
  /(?:不|未|尚不|尚未|还不|还未|仍未|未能|并未|并非|没有|没能|无法)(?:[ \t]{0,2}(?:能|可|全部|全数|完全))?[ \t]{0,2}(?:独立验收|异构复审|复审|终审|验收)?通过/g;

const NEGATED_NO_BLOCKER_RE =
  /(?:不|未|并非|尚不|还不)[ \t]{0,2}(?:是|属|算)?[ \t]{0,2}无剩余阻断/g;

function classifyMessageVerdict(
  msg: SwarmMessage,
  authorRole: string | undefined,
  hasWorkerTargets: boolean,
  isSwarmCompleted: boolean
): SwarmSemanticVerdict {
  const tag = (msg.tag || '').toLowerCase();
  const kind = (msg.kind || '').toLowerCase();
  const body = msg.body || '';
  const author = (msg.author || '').toLowerCase();

  if (author === 'monitor' || kind === 'stall' || tag === '[stall]') return 'stall';
  if (tag === '[merged]') return 'merged';
  if (author === 'system' || kind === 'system') return 'system';
  if (kind === 'epoch' || tag === '[epoch]') return 'epoch';
  if (tag === '[quota]' || tag === '[blocked]' || tag === '[out-of-scope]' || kind === 'alert') {
    return 'alert';
  }

  // Worker assignment briefs & #1 initial swarm contract are always dispatches, even if they mention GO/NO-GO/[done] instructions
  if (kind === 'brief') return 'dispatch';
  if (msg.seq === 1 && author === 'coordinator') return 'dispatch';

  // Coordinator task dispatches targeting workers (without explicit [done]/decision closeout) take precedence over meta instructions
  if ((author === 'coordinator' || author === 'human') && hasWorkerTargets && kind !== 'decision' && tag !== '[done]') {
    return 'dispatch';
  }

  const baseBody = stripInstructionAndHistoricalVerdictNoise(body);
  // Capture explicit negation / active-blocker signals BEFORE removing negated GO tokens
  const hasNegatedGo =
    /(?:不|未|勿|莫|别|非|无|尚不|尚未|还不|还未|暂不|仍不|仍未|无法|不能|不可|难以|未达|没法)(?:[ \t]{0,4}(?:满足|达到|符合|具备|通过|构成|能|可|予|给|给出|算|达|准|宜|应|得))?[ \t]{0,4}GO\b/i.test(
      baseBody
    );
  const hasBlockingPhrase = computeActiveBlockingSignal(baseBody);

  const cleanedBody = baseBody
    .replace(NEGATED_GO_RE, ' ')
    .replace(NEGATED_PASS_RE, ' ')
    .replace(NEGATED_NO_BLOCKER_RE, ' ');

  const firstLine = (cleanedBody.split('\n').find((ln) => ln.trim().length > 0) || '')
    .trim()
    .replace(/^(?:@[a-z0-9][a-z0-9_-]{0,23}[ \t,:：]*)+/i, '')
    .replace(/^\[(?:done|checkpoint|decision)\][ \t]*/i, '')
    .replace(/^(?:@[a-z0-9][a-z0-9_-]{0,23}[ \t,:：]*)+/i, '')
    .replace(/^[*_#\-\s]+/, '');

  // Priority 1: Explicit current-round NO-GO or opening-line NO-GO always wins immediately
  const hasExplicitCurrentNoGo =
    /(?:本轮|本次|当前|最终|维持|继续|仍)(?:[ \t]{0,2}(?:的)?[ \t]{0,2}(?:结论|裁决|结果|评审))?[ \t:：，,为是]{0,6}(?:仍为?[ \t]{0,4})?(?:#[0-9]+[ \t]{0,4}(?:的[ \t]{0,4})?)?(?:V\d+[ \t]{1,4})?NO[-\s]?GO\b/i.test(
      cleanedBody
    );
  if (
    hasExplicitCurrentNoGo ||
    /^(?:V\d+[ \t]+)?NO[-\s]?GO\b/i.test(firstLine) ||
    /^(?:暂缓合入|不予通过|退回修改|阻断合入)/.test(firstLine)
  ) {
    return 'no-go';
  }

  const anyRemainingNoGo = /\bNO[-\s]?GO\b/i.test(cleanedBody) || hasBlockingPhrase;
  const goForbidden = anyRemainingNoGo || hasNegatedGo;

  // Priority 2: Opening-line GO or explicit current-round GO (only when zero NO-GO / blocker / negated-GO signal exists)
  if (!goForbidden) {
    if (/^(?:V\d+[ \t]+)?GO\b/.test(firstLine)) {
      return 'go';
    }
    const hasExplicitCurrentGo =
      /(?<!上轮|前轮|上一轮|首轮|此前|之前|旧|原|推翻|撤回)(?:本轮|本次|当前|最终|结论|裁决)(?:[ \t]{0,2}(?:结论|裁决|结果))?[ \t:：，,为是]{0,6}(?:V\d+[ \t]{1,4})?GO\b/.test(
        cleanedBody
      );
    if (hasExplicitCurrentGo) {
      return 'go';
    }
  }

  // Priority 3: Verifier / decision body-level verdict when not stated as the very first token
  const isReviewOrDecisionPost =
    authorRole === 'verifier' ||
    authorRole === 'visual-verifier' ||
    kind === 'decision' ||
    (author === 'coordinator' && !hasWorkerTargets);

  if (isReviewOrDecisionPost) {
    if (anyRemainingNoGo) return 'no-go';
    if (!goForbidden) {
      const hasExplicitGo =
        /\b(?:V\d+[ \t]+)?GO\b/.test(cleanedBody) ||
        ((authorRole === 'verifier' || authorRole === 'visual-verifier') &&
          (tag === '[done]' || tag === '[checkpoint]') &&
          /(?:独立验收通过|异构复审通过|复审通过|终审通过|无剩余阻断)/.test(cleanedBody));
      if (hasExplicitGo) return 'go';
    }
  }

  if (tag === '[done]' || kind === 'done') {
    if (isSwarmCompleted && author === 'coordinator' && (msg.mentions || []).length === 0) {
      return 'closeout';
    }
    return 'done';
  }

  if (tag === '[checkpoint]' || kind === 'checkpoint') {
    return 'checkpoint';
  }
  if ((author === 'coordinator' || author === 'human') && hasWorkerTargets) {
    return 'dispatch';
  }
  return 'discussion';
}

/* ============================================================================
 * Core Enrichment & Phase Segmentation
 * ========================================================================== */

export function enrichSwarmMessages(detail: SwarmDetailResponse): {
  messages: SwarmEnrichedMessage[];
  phases: SwarmPhaseSegment[];
} {
  const rosterNames = new Set(detail.members.map((m) => m.name.toLowerCase()));
  rosterNames.add('coordinator');
  rosterNames.add('human');

  const roleByMember = new Map<string, string>();
  for (const m of detail.members) {
    roleByMember.set(m.name.toLowerCase(), m.role);
  }
  roleByMember.set('coordinator', 'coordinator');

  const msgBySeq = new Map<number, SwarmMessage>();
  for (const msg of detail.messages) {
    msgBySeq.set(msg.seq, msg);
  }

  const isSwarmCompleted =
    detail.swarm.status === 'completed' || detail.swarm.status === 'archived';

  const prelim: Omit<SwarmEnrichedMessage, 'phaseIndex'>[] = detail.messages.map((msg) => {
    const authorLow = (msg.author || '').toLowerCase();
    const isStall =
      authorLow === 'monitor' || msg.kind === 'stall' || (msg.tag || '').toLowerCase() === '[stall]';
    const isSystem = authorLow === 'system' || msg.kind === 'system';

    const targetSet = new Set<string>();
    let isBroadcast = false;
    let hasRawAllMention = false;
    let inferredTargetFromRef = false;

    if (!isStall && !isSystem) {
      for (const men of msg.mentions || []) {
        const mLow = men.toLowerCase();
        if (mLow === 'all') {
          isBroadcast = true;
          hasRawAllMention = true;
        } else if (mLow !== authorLow && rosterNames.has(mLow)) {
          targetSet.add(mLow);
        }
      }

      if (hasRawAllMention) {
        // Resolve unexpanded raw 'all' recipients consistently by member creation time across Topology, Cockpit, and Timeline
        for (const mem of detail.members) {
          const mLow = mem.name.toLowerCase();
          const existedAtPostTime =
            !mem.created_at || !msg.created_at || mem.created_at <= msg.created_at;
          if (mLow !== authorLow && existedAtPostTime) {
            targetSet.add(mLow);
          }
        }
        if (authorLow !== 'coordinator' && !detail.members.some((m) => m.name.toLowerCase() === 'coordinator')) {
          targetSet.add('coordinator');
        }
      }

      const bodyWithoutCode = (msg.body || '')
        .replace(/```[\s\S]*?```/g, ' ')
        .replace(/`[^`\n]+`/g, ' ');
      if (!isBroadcast && /(?:^|[\s([{,;，；])@all\b/i.test(bodyWithoutCode)) {
        isBroadcast = true;
      }

      // Catch un-@'d leading member address (linear-time anchored after trimStart)
      const trimmedStart = (msg.body || '').trimStart();
      const leadMatch = /^(?:\[[a-z_-]+\][ \t]+)?@?([a-z0-9][a-z0-9_-]{0,23})(?=[\s,，:：])/i.exec(
        trimmedStart
      );
      if (leadMatch) {
        const cand = leadMatch[1].toLowerCase();
        if (cand !== authorLow && cand !== 'all' && rosterNames.has(cand)) {
          targetSet.add(cand);
        }
      }

      // Infer reply target from latest referenced #seq if no explicit recipient
      if (targetSet.size === 0 && !isBroadcast && (msg.refs || []).length > 0) {
        const sortedRefs = [...msg.refs].filter((r) => r < msg.seq).sort((a, b) => b - a);
        for (const rSeq of sortedRefs) {
          const refMsg = msgBySeq.get(rSeq);
          if (!refMsg) continue;
          const refAuthor = (refMsg.author || '').toLowerCase();
          if (
            refAuthor &&
            refAuthor !== authorLow &&
            refAuthor !== 'monitor' &&
            refAuthor !== 'system' &&
            rosterNames.has(refAuthor)
          ) {
            targetSet.add(refAuthor);
            inferredTargetFromRef = true;
            break;
          }
        }
      }
    }

    const targets = Array.from(targetSet);
    const hasWorkerTargets = targets.some((t) => t !== 'coordinator' && t !== 'human');
    const verdict = classifyMessageVerdict(
      msg,
      roleByMember.get(authorLow),
      hasWorkerTargets,
      isSwarmCompleted
    );

    return {
      raw: msg,
      seq: msg.seq,
      author: msg.author,
      targets,
      isBroadcast,
      inferredTargetFromRef,
      isStall,
      isSystem,
      verdict,
      verdictLabel: VERDICT_LABELS[verdict],
      headline: extractHumanHeadline(msg.body),
      evidence: isStall || isSystem ? [] : extractEvidenceChips(msg.body),
    };
  });

  if (prelim.length === 0) {
    return { messages: [], phases: [] };
  }

  // Determine phase start indices
  const boundaryIdxs: number[] = [0];
  const hasExplicitEpochs = prelim.some((p) => p.verdict === 'epoch' && p.seq > 1);

  if (hasExplicitEpochs) {
    prelim.forEach((p, idx) => {
      if (idx > 0 && p.verdict === 'epoch') {
        boundaryIdxs.push(idx);
      }
    });
    // If many posts exist after the last [epoch], check for final closeout or sub-wave
    const lastIdx = boundaryIdxs[boundaryIdxs.length - 1];
    if (prelim.length - lastIdx > 26) {
      for (let i = lastIdx + 16; i < prelim.length - 4; i++) {
        const p = prelim[i];
        if (
          p.verdict === 'merged' ||
          (p.author.toLowerCase() === 'coordinator' &&
            (p.verdict === 'checkpoint' || p.verdict === 'dispatch'))
        ) {
          boundaryIdxs.push(i);
          break;
        }
      }
    }
  } else if (prelim.length > 18) {
    // Automatic natural phase segmentation for long uncompacted boards (e.g. 128-post swm_753410e03fc8)
    const minGap = Math.max(12, Math.floor(prelim.length / 5));
    let lastBoundary = 0;
    for (let i = minGap; i < prelim.length - 3; i++) {
      if (i - lastBoundary < minGap) continue;
      const p = prelim[i];
      const isStrongBoundary =
        p.verdict === 'merged' ||
        p.verdict === 'epoch' ||
        (p.author.toLowerCase() === 'coordinator' &&
          (p.verdict === 'checkpoint' ||
            (p.verdict === 'dispatch' && p.raw.refs.length >= 2))) ||
        (p.verdict === 'go' && i < prelim.length - 6);
      if (isStrongBoundary) {
        boundaryIdxs.push(i);
        lastBoundary = i;
        if (boundaryIdxs.length >= 6) break;
      }
    }
  }

  const phases: SwarmPhaseSegment[] = boundaryIdxs.map((startIdx, pIdx) => {
    const nextIdx = pIdx + 1 < boundaryIdxs.length ? boundaryIdxs[pIdx + 1] : prelim.length;
    const slice = prelim.slice(startIdx, nextIdx);
    const substantive = slice.filter((x) => !x.isStall && !x.isSystem);
    const anchor = substantive[0] || slice[0];
    const tailMilestone =
      [...substantive]
        .reverse()
        .find((x) =>
          ['closeout', 'go', 'merged', 'no-go', 'done', 'checkpoint', 'epoch'].includes(x.verdict)
        ) || anchor;

    const partSet = new Set<string>();
    for (const s of substantive) {
      partSet.add(s.author);
    }

    let phaseShortTitle = anchor.headline.slice(0, 26);
    if (pIdx === 0 && anchor.seq === 1) {
      phaseShortTitle = '立项与并行派单';
    } else if (tailMilestone.verdict === 'closeout') {
      phaseShortTitle = '终审与结项收口';
    } else if (tailMilestone.verdict === 'go' || tailMilestone.verdict === 'merged') {
      phaseShortTitle = '验收通过与合流';
    } else if (anchor.verdict === 'epoch') {
      phaseShortTitle = '阶段归档新基线';
    } else if (substantive.some((x) => x.verdict === 'no-go')) {
      phaseShortTitle = '多轮审查与修复';
    } else {
      phaseShortTitle = tailMilestone.headline.slice(0, 22);
    }

    return {
      index: pIdx,
      label: `阶段 ${pIdx + 1}`,
      title: phaseShortTitle,
      startSeq: slice[0].seq,
      endSeq: slice[slice.length - 1].seq,
      postCount: substantive.length,
      milestoneSeq: tailMilestone?.seq ?? null,
      verdict: tailMilestone?.verdict ?? 'discussion',
      participants: Array.from(partSet).slice(0, 6),
    };
  });

  let bPtr = 0;
  const messages: SwarmEnrichedMessage[] = prelim.map((p, idx) => {
    while (bPtr + 1 < boundaryIdxs.length && idx >= boundaryIdxs[bPtr + 1]) {
      bPtr++;
    }
    return { ...p, phaseIndex: bPtr };
  });

  return { messages, phases };
}

/* ============================================================================
 * Module A: Directed Collaboration Topology Graph Builder
 * ========================================================================== */

export function resolveMemberTier(m: SwarmMember): SwarmTopologyTier {
  if (m.role === 'coordinator' || m.name === 'coordinator') return 0;
  if (m.role === 'verifier' || m.role === 'visual-verifier') return 2;
  if (
    m.workspace_mode === 'worktree' ||
    m.role === 'author' ||
    m.role === 'sub-author' ||
    m.role === 'researcher'
  ) {
    return 1;
  }
  if (m.driver === 'attach') return 0;
  return 1;
}

export function computeBatonSummary(
  detail: SwarmDetailResponse,
  enriched: SwarmEnrichedMessage[],
  isCompletedSwarm: boolean
): SwarmBatonSummary {
  const substantive = enriched.filter((m) => !m.isStall && !m.isSystem);
  const lastPost = substantive[substantive.length - 1] || null;

  if (isCompletedSwarm || lastPost?.verdict === 'closeout') {
    return {
      state: 'completed',
      holders: [],
      headline: lastPost
        ? `已在 #${lastPost.seq} 正式结项收口：${lastPost.headline}`
        : '工作群已完结归档',
      refSeq: lastPost?.seq ?? null,
    };
  }

  const workingMembers = detail.members.filter(
    (m) => m.state === 'working' || m.state === 'spawning' || m.state === 'merging'
  );
  if (workingMembers.length > 0) {
    const names = workingMembers.map((m) => m.name);
    return {
      state: 'working',
      holders: names,
      headline: `正在并行执行回合：${names.map((n) => `@${n}`).join(', ')}`,
      refSeq: lastPost?.seq ?? null,
    };
  }

  // Quiescent standing workgroup check: last post is [epoch] or unmentioned coordinator [checkpoint]
  if (
    lastPost &&
    (lastPost.verdict === 'epoch' ||
      (lastPost.author.toLowerCase() === 'coordinator' &&
        lastPost.verdict === 'checkpoint' &&
        lastPost.targets.length === 0))
  ) {
    return {
      state: 'quiescent',
      holders: [],
      headline: `阶段收口静默待命（基线 #${lastPost.seq}，0 Token 休眠中）`,
      refSeq: lastPost.seq,
    };
  }

  if (lastPost && lastPost.targets.length > 0) {
    const targetBlocked = detail.members.filter(
      (m) =>
        lastPost.targets.includes(m.name.toLowerCase()) &&
        (m.state === 'blocked' || Boolean(m.block_reason))
    );
    if (targetBlocked.length > 0) {
      return {
        state: 'attention',
        holders: targetBlocked.map((m) => m.name),
        headline: `目标成员受阻待处理：${targetBlocked
          .map((m) => `@${m.name}(${m.block_reason || 'blocked'})`)
          .join(', ')}`,
        refSeq: lastPost.seq,
      };
    }
    if (lastPost.targets.includes('coordinator')) {
      return {
        state: 'awaiting_coordinator',
        holders: ['coordinator'],
        headline: `@${lastPost.author} 已在 #${lastPost.seq} 回报 (${lastPost.verdictLabel})，等待 @coordinator 裁决/下一步`,
        refSeq: lastPost.seq,
      };
    }
    return {
      state: 'awaiting_coordinator',
      holders: lastPost.targets,
      headline: `#${lastPost.seq} 已点名 ${lastPost.targets.map((t) => `@${t}`).join(', ')} 待响应`,
      refSeq: lastPost.seq,
    };
  }

  const activeBlocked = detail.members.filter(
    (m) => m.state !== 'killed' && (m.state === 'blocked' || Boolean(m.block_reason))
  );
  if (activeBlocked.length > 0) {
    return {
      state: 'attention',
      holders: activeBlocked.map((m) => m.name),
      headline: `${activeBlocked.length} 个成员处于阻塞态：${activeBlocked
        .map((m) => `@${m.name}(${m.block_reason || 'blocked'})`)
        .join(', ')}`,
      refSeq: lastPost?.seq ?? null,
    };
  }

  return {
    state: 'quiescent',
    holders: ['coordinator'],
    headline: '全员空闲待命（0 Token 挂起）',
    refSeq: lastPost?.seq ?? null,
  };
}

export function buildSwarmTopologyGraph(
  detail: SwarmDetailResponse,
  enriched: SwarmEnrichedMessage[],
  quotaByNodeProv: Record<string, number | null>,
  includeRetired = false
): SwarmTopologyGraphModel {
  const substantive = enriched.filter((m) => !m.isStall && !m.isSystem);
  const lastPost = substantive[substantive.length - 1] || null;
  const isCompletedSwarm =
    detail.swarm.status === 'completed' || detail.swarm.status === 'archived';

  const baton = computeBatonSummary(detail, enriched, isCompletedSwarm);
  const batonSet = new Set(baton.holders.map((h) => h.toLowerCase()));

  const sentByMember = new Map<string, number>();
  const recvByMember = new Map<string, number>();
  const lastSeqByAuthor = new Map<string, { seq: number; verdict: SwarmSemanticVerdict }>();

  for (const m of substantive) {
    const aLow = m.author.toLowerCase();
    sentByMember.set(aLow, (sentByMember.get(aLow) || 0) + 1);
    lastSeqByAuthor.set(aLow, { seq: m.seq, verdict: m.verdict });
    for (const t of m.targets) {
      const tLow = t.toLowerCase();
      recvByMember.set(tLow, (recvByMember.get(tLow) || 0) + 1);
    }
  }

  let retiredHiddenCount = 0;
  const visibleMembers = detail.members.filter((m) => {
    if (m.state !== 'killed') return true;
    const mLow = m.name.toLowerCase();
    const contributed =
      Boolean(m.merged_commit) ||
      m.has_diff ||
      (sentByMember.get(mLow) || 0) > 0 ||
      (recvByMember.get(mLow) || 0) > 0;
    if (isCompletedSwarm && contributed) {
      // Auto-retired workers at [done] closeout remain part of the completed swarm topology
      return true;
    }
    if (includeRetired) return true;
    retiredHiddenCount++;
    return false;
  });

  const visibleNameMap = new Map<string, SwarmMember>();
  for (const m of visibleMembers) {
    visibleNameMap.set(m.name.toLowerCase(), m);
  }

  const nodes: SwarmTopologyNode[] = visibleMembers.map((m) => {
    const mLow = m.name.toLowerCase();
    const tier = resolveMemberTier(m);
    const prov = (m.provider_model || m.agent_kind || '').split('/')[0].toLowerCase();
    const quotaPct = quotaByNodeProv[`${m.node_id}:${prov}`] ?? null;
    const lastAuth = lastSeqByAuthor.get(mLow);
    const isExternalPeer = tier === 0 && m.driver === 'attach' && m.name !== 'coordinator';
    const resolvedFilesCount =
      m.diff_stat?.files_count ??
      (m.diff_stat as { files_changed?: number } | undefined)?.files_changed ??
      m.diff_stat?.files?.length ??
      0;

    let displayStatus: SwarmMemberDisplayStatus = 'waiting';
    let displayStatusLabel = '待命 0 TOK';
    let historicalNote: string | null = null;

    if (isCompletedSwarm) {
      if (m.merged_commit) {
        displayStatus = 'merged';
        displayStatusLabel = `已合入 ${m.merged_commit.slice(0, 7)}`;
      } else if (lastAuth || m.last_seen_seq > 0 || m.name === 'coordinator') {
        displayStatus = 'completed';
        displayStatusLabel = lastAuth ? `已完结 #${lastAuth.seq}` : '已结项归档';
      } else {
        displayStatus = 'retired';
        displayStatusLabel = '未参与/已归档';
      }
      if (m.block_reason) {
        historicalNote = `结项前记录: ${m.block_reason}`;
      }
    } else if (m.state === 'killed') {
      displayStatus = 'retired';
      displayStatusLabel = m.merged_commit ? `已合入并退役` : '已退役';
    } else if (m.state === 'working' || m.state === 'spawning' || m.state === 'merging') {
      displayStatus = 'working';
      displayStatusLabel =
        m.state === 'merging' ? '合入中…' : m.state === 'spawning' ? '拉起中…' : '运行中';
    } else if (m.state === 'blocked' || m.block_reason) {
      displayStatus = 'blocked';
      displayStatusLabel = m.block_reason
        ? `受阻 · ${m.block_reason.toUpperCase()}`
        : '受阻 BLOCKED';
    } else if (m.merged_commit) {
      displayStatus = 'merged';
      displayStatusLabel = `已合入 ${m.merged_commit.slice(0, 7)}`;
    } else if (isExternalPeer) {
      displayStatus = 'external';
      displayStatusLabel = '外部挂载在线';
    } else if (m.name === 'coordinator' && detail.coordinator_presence) {
      const cp: SwarmCoordinatorPresence = detail.coordinator_presence;
      displayStatus = cp.is_online ? 'waiting' : 'retired';
      displayStatusLabel = cp.listening
        ? `E${cp.epoch} · 监听中`
        : cp.pending_attach
        ? `E${cp.epoch} · 待接手`
        : cp.is_online
        ? `E${cp.epoch} · 在岗`
        : `E${cp.epoch} · 已离线`;
    }

    return {
      name: m.name,
      member: m,
      tier,
      nodeId: m.node_id,
      driver: m.driver,
      role: m.role,
      modelFamily: m.model_family,
      modelShort: shortenModelSlug(m.provider_model, m.agent_kind),
      displayStatus,
      displayStatusLabel,
      historicalNote,
      quotaPct,
      showQuotaAlarm: !isCompletedSwarm && quotaPct != null && quotaPct < 3,
      sentCount: sentByMember.get(mLow) || 0,
      receivedCount: recvByMember.get(mLow) || 0,
      lastPostSeq: lastAuth?.seq ?? null,
      lastVerdict: lastAuth?.verdict ?? null,
      holdsBaton: !isCompletedSwarm && batonSet.has(mLow),
      hasDiff: m.has_diff || resolvedFilesCount > 0,
      insertions: m.diff_stat?.insertions ?? 0,
      deletions: m.diff_stat?.deletions ?? 0,
      filesCount: resolvedFilesCount,
      mergedCommit: m.merged_commit,
    };
  });

  const tiers: [SwarmTopologyNode[], SwarmTopologyNode[], SwarmTopologyNode[]] = [[], [], []];
  for (const n of nodes) {
    tiers[n.tier].push(n);
  }

  // Build directed collaboration edges from substantive messages
  const edgeMap = new Map<string, SwarmTopologyEdge>();
  for (const msg of substantive) {
    const fromMem = visibleNameMap.get(msg.author.toLowerCase());
    if (!fromMem) continue;

    const recipients: SwarmMember[] = [];
    for (const tLow of msg.targets) {
      const toMem = visibleNameMap.get(tLow);
      if (toMem && toMem.name !== fromMem.name) {
        recipients.push(toMem);
      }
    }

    for (const toMem of recipients) {
      const key = `${fromMem.name}->${toMem.name}`;
      const prev = edgeMap.get(key);
      if (!prev) {
        edgeMap.set(key, {
          id: key,
          from: fromMem.name,
          to: toMem.name,
          count: 1,
          lastSeq: msg.seq,
          lastVerdict: msg.verdict,
          lastVerdictLabel: msg.verdictLabel,
          lastHeadline: msg.headline,
          isLatestHop: false,
          isActiveFlow: false,
          seqs: [msg.seq],
        });
      } else {
        prev.count += 1;
        prev.lastSeq = msg.seq;
        prev.lastVerdict = msg.verdict;
        prev.lastVerdictLabel = msg.verdictLabel;
        prev.lastHeadline = msg.headline;
        prev.seqs.push(msg.seq);
      }
    }
  }

  // Add subtle structural fallback edges for newly added silent workers so they don't float disconnected
  const coordNode = nodes.find((n) => n.name === 'coordinator') || tiers[0][0];
  if (coordNode) {
    for (const n of nodes) {
      if (n.name === coordNode.name || (n.tier === 0 && n.driver === 'attach')) continue;
      const hasAnyEdge = Array.from(edgeMap.values()).some(
        (e) => e.from === n.name || e.to === n.name
      );
      if (!hasAnyEdge) {
        const key = `${coordNode.name}->${n.name}`;
        edgeMap.set(key, {
          id: key,
          from: coordNode.name,
          to: n.name,
          count: 0,
          lastSeq: 0,
          lastVerdict: 'dispatch',
          lastVerdictLabel: '席位待命',
          lastHeadline: '已分配席位，等待首次唤醒派单',
          isLatestHop: false,
          isActiveFlow: false,
          seqs: [],
        });
      }
    }
  }

  // Mark latest hop & active working flow edges (only on active swarms so completed swarms remain calm)
  if (!isCompletedSwarm && lastPost) {
    for (const tLow of lastPost.targets) {
      const toMem = visibleNameMap.get(tLow);
      const fromMem = visibleNameMap.get(lastPost.author.toLowerCase());
      if (fromMem && toMem && fromMem.name !== toMem.name) {
        const e = edgeMap.get(`${fromMem.name}->${toMem.name}`);
        if (e) {
          e.isLatestHop = true;
          if (toMem.state === 'working' || toMem.state === 'spawning') {
            e.isActiveFlow = true;
          }
        }
      }
    }
  }
  if (!isCompletedSwarm) {
    for (const n of nodes) {
      if (n.displayStatus === 'working') {
        // Highlight most recent incoming edge to any currently working member
        let bestEdge: SwarmTopologyEdge | null = null;
        for (const e of edgeMap.values()) {
          if (e.to === n.name && (!bestEdge || e.lastSeq > bestEdge.lastSeq)) {
            bestEdge = e;
          }
        }
        if (bestEdge) {
          bestEdge.isActiveFlow = true;
        }
      }
    }
  }

  const hostZones = Array.from(new Set(nodes.map((n) => n.nodeId)));

  return {
    isCompletedSwarm,
    nodes,
    tiers,
    edges: Array.from(edgeMap.values()).sort((a, b) => a.lastSeq - b.lastSeq),
    hostZones,
    baton,
    retiredHiddenCount,
  };
}

/* ============================================================================
 * Module C: Executive Summary & Round Accordion Stream Grouping
 * ========================================================================== */

export function buildExecutiveSummary(
  detail: SwarmDetailResponse,
  enriched: SwarmEnrichedMessage[],
  phases: SwarmPhaseSegment[]
): SwarmExecutiveSummary {
  const substantive = enriched.filter((m) => !m.isStall && !m.isSystem);
  const lastPost = substantive[substantive.length - 1] || null;
  const isCompleted =
    detail.swarm.status === 'completed' || detail.swarm.status === 'archived';

  const exactFirstPost =
    enriched.find((m) => m.seq === 1 && !m.isStall && !m.isSystem) || null;
  const goalHeadline = exactFirstPost
    ? extractHumanHeadline(exactFirstPost.raw.body, 145)
    : detail.swarm.title;

  const latestMilestone =
    [...substantive]
      .reverse()
      .find((m) =>
        ['closeout', 'go', 'merged', 'no-go', 'done', 'checkpoint', 'epoch'].includes(m.verdict)
      ) || lastPost;

  const baton = computeBatonSummary(detail, enriched, isCompleted);
  const activePhaseIndex = Math.max(0, phases.length - 1);

  // Compute smart initial landing seq when board is long (> 12 substantive posts)
  let recommendedLandingSeq: number | null = null;
  if (substantive.length > 12) {
    const lastPhase = phases[phases.length - 1];
    const tailAnchor = substantive[Math.max(0, substantive.length - 6)];
    if (lastPhase && substantive.length - phases.length > 0) {
      // Land on the start of the active phase unless the active phase itself has >14 posts, in which case land ~6 posts from bottom
      const lastPhaseMsgs = substantive.filter((m) => m.phaseIndex === lastPhase.index);
      recommendedLandingSeq =
        lastPhaseMsgs.length <= 14 ? lastPhase.startSeq : tailAnchor.seq;
    } else {
      recommendedLandingSeq = tailAnchor.seq;
    }
  }

  const pendingDiffMembers = isCompleted
    ? []
    : detail.members
        .filter((m) => m.state !== 'killed' && m.has_diff && !m.merged_commit)
        .map((m) => m.name);

  const blockedMembers = isCompleted
    ? []
    : detail.members
        .filter((m) => m.state !== 'killed' && (m.state === 'blocked' || Boolean(m.block_reason)))
        .map((m) => `${m.name}(${m.block_reason || 'blocked'})`);

  return {
    isCompleted,
    goalHeadline,
    goalSeq: exactFirstPost?.seq ?? null,
    latestMilestoneSeq: latestMilestone?.seq ?? null,
    latestMilestoneAuthor: latestMilestone?.author ?? null,
    latestMilestoneVerdict: latestMilestone?.verdict ?? null,
    latestMilestoneHeadline: latestMilestone?.headline ?? null,
    baton,
    phases,
    activePhaseIndex,
    recommendedLandingSeq,
    pendingDiffMembers,
    blockedMembers,
  };
}

export function buildStreamBlocks(
  visibleItems: SwarmEnrichedMessage[],
  options: {
    groupRounds: boolean;
    hasActiveFilter: boolean;
    highlightedSeq: number | null;
    compactSeq?: number;
  }
): SwarmStreamBlock[] {
  if (!options.groupRounds || options.hasActiveFilter || visibleItems.length <= 9) {
    return visibleItems.map((item) => ({
      kind: 'single',
      id: `post-${item.seq}`,
      item,
    }));
  }

  // Keep final 6 visible items always unfolded so the active frontier is immediately readable
  const tailKeepStartIdx = Math.max(1, visibleItems.length - 6);
  const blocks: SwarmStreamBlock[] = [];
  let buffer: SwarmEnrichedMessage[] = [];

  const flushBuffer = () => {
    if (buffer.length === 0) return;
    if (buffer.length < 3) {
      for (const it of buffer) {
        blocks.push({ kind: 'single', id: `post-${it.seq}`, item: it });
      }
      buffer = [];
      return;
    }

    const partSet = new Set<string>();
    for (const it of buffer) {
      if (!it.isStall && !it.isSystem) partSet.add(it.author);
    }
    const lastSubstantive =
      [...buffer].reverse().find((x) => !x.isStall && !x.isSystem) || buffer[buffer.length - 1];

    const hasNoGo = buffer.some((x) => x.verdict === 'no-go');
    const hasGo = buffer.some((x) => x.verdict === 'go' || x.verdict === 'merged');
    const roundTitle = hasNoGo
      ? `多轮审查与修复闭环 (#${buffer[0].seq}–#${buffer[buffer.length - 1].seq})`
      : hasGo
      ? `切片交付与验收回合 (#${buffer[0].seq}–#${buffer[buffer.length - 1].seq})`
      : `阶段协作交互回合 (#${buffer[0].seq}–#${buffer[buffer.length - 1].seq})`;

    blocks.push({
      kind: 'round',
      id: `round-${buffer[0].seq}-${buffer[buffer.length - 1].seq}`,
      phaseIndex: buffer[0].phaseIndex,
      title: roundTitle,
      startSeq: buffer[0].seq,
      endSeq: buffer[buffer.length - 1].seq,
      items: [...buffer],
      participants: Array.from(partSet),
      outcomeVerdict: lastSubstantive.verdict,
      outcomeLabel: lastSubstantive.verdictLabel,
      outcomeHeadline: lastSubstantive.headline,
    });
    buffer = [];
  };

  visibleItems.forEach((item, idx) => {
    const isPinnedStandalone =
      item.seq === 1 ||
      item.verdict === 'epoch' ||
      item.verdict === 'closeout' ||
      (options.compactSeq != null && options.compactSeq > 0 && item.seq === options.compactSeq) ||
      idx >= tailKeepStartIdx;

    if (isPinnedStandalone) {
      flushBuffer();
      blocks.push({ kind: 'single', id: `post-${item.seq}`, item });
      return;
    }

    if (buffer.length > 0 && buffer[0].phaseIndex !== item.phaseIndex) {
      flushBuffer();
    }
    buffer.push(item);
    if (buffer.length >= 14) {
      flushBuffer();
    }
  });

  flushBuffer();
  return blocks;
}
