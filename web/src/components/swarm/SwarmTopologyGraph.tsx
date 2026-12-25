import React, { useId, useMemo, useState } from 'react';
import {
  ArrowRight,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Eye,
  EyeOff,
  FileCode,
  Link2,
  Network,
  Radio,
  Server,
  X,
  Zap,
} from 'lucide-react';
import type { SwarmDetailResponse } from '../../types/telemetry';
import { familyBadgeStyle } from './SwarmDiffDrawer';
import {
  buildSwarmTopologyGraph,
  verdictToneStyle,
  type SwarmEnrichedMessage,
  type SwarmPairFilter,
  type SwarmSemanticVerdict,
  type SwarmTopologyEdge,
  type SwarmTopologyNode,
  type SwarmTopologyTier,
} from './swarmVisualEngine';

export interface SwarmTopologyGraphProps {
  detail: SwarmDetailResponse;
  enrichedMessages: SwarmEnrichedMessage[];
  quotaByNodeProv: Record<string, number | null>;
  selectedMemberFilter: string;
  pairFilter: SwarmPairFilter | null;
  onSelectMemberFilter: (name: string) => void;
  onSelectPairFilter: (pair: SwarmPairFilter | null) => void;
  onInspectMember: (name: string) => void;
  onJumpSeq: (seq: number) => void;
  defaultExpanded?: boolean;
}

interface PositionedNode {
  node: SwarmTopologyNode;
  x: number;
  y: number;
  w: number;
  h: number;
  cx: number;
  cy: number;
  tier: SwarmTopologyTier;
  subCol: number;
  subCols: number;
  row: number;
}

interface TierZoneLayout {
  tier: SwarmTopologyTier;
  code: string;
  title: string;
  emptyLabel: string;
  x: number;
  y: number;
  w: number;
  h: number;
  subCols: number;
  nodeCount: number;
}

interface RoutedEdge {
  edge: SwarmTopologyEdge;
  path: string;
  labelX: number;
  labelY: number;
  strokeWidth: number;
  tone: { color: string; bg: string; border: string };
  markerTone: 'ok' | 'warn' | 'accent' | 'muted';
  isStandby: boolean;
}

interface LayoutModel {
  width: number;
  height: number;
  zones: [TierZoneLayout, TierZoneLayout, TierZoneLayout];
  positionedNodes: PositionedNode[];
  routedEdges: RoutedEdge[];
}

const TIER_META: Record<
  SwarmTopologyTier,
  { code: string; title: string; shortLabel: string; emptyLabel: string }
> = {
  0: {
    code: '01',
    title: '统筹与外部挂载',
    shortLabel: '统筹',
    emptyLabel: '暂无统筹节点',
  },
  1: {
    code: '02',
    title: '执行 Worktrees',
    shortLabel: '执行',
    emptyLabel: '待分配执行成员',
  },
  2: {
    code: '03',
    title: '异构审查门禁',
    shortLabel: '审查',
    emptyLabel: '待分配异构审查',
  },
};

function clamp(val: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, val));
}

function edgeMatchesPair(edge: SwarmTopologyEdge, pair: SwarmPairFilter | null): boolean {
  if (!pair) return false;
  const a = pair.a.toLowerCase();
  const b = pair.b.toLowerCase();
  const f = edge.from.toLowerCase();
  const t = edge.to.toLowerCase();
  return (f === a && t === b) || (f === b && t === a);
}

function nodeInPair(nodeName: string, pair: SwarmPairFilter | null): boolean {
  if (!pair) return false;
  const n = nodeName.toLowerCase();
  return n === pair.a.toLowerCase() || n === pair.b.toLowerCase();
}

function verdictMarkerTone(verdict: SwarmSemanticVerdict): 'ok' | 'warn' | 'accent' | 'muted' {
  switch (verdict) {
    case 'go':
    case 'closeout':
    case 'done':
    case 'merged':
      return 'ok';
    case 'no-go':
    case 'alert':
    case 'stall':
      return 'warn';
    case 'checkpoint':
    case 'dispatch':
    case 'epoch':
      return 'accent';
    default:
      return 'muted';
  }
}

function evalCubic(
  x0: number,
  y0: number,
  cx1: number,
  cy1: number,
  cx2: number,
  cy2: number,
  x3: number,
  y3: number,
  t: number
): { x: number; y: number } {
  const mt = 1 - t;
  const mt2 = mt * mt;
  const t2 = t * t;
  return {
    x: mt2 * mt * x0 + 3 * mt2 * t * cx1 + 3 * mt * t2 * cx2 + t2 * t * x3,
    y: mt2 * mt * y0 + 3 * mt2 * t * cy1 + 3 * mt * t2 * cy2 + t2 * t * y3,
  };
}

function minAllNodesClearance(
  px: number,
  py: number,
  nodes: PositionedNode[],
  halfW = 40,
  halfH = 12
): number {
  let minClear = Infinity;
  for (const pn of nodes) {
    const dx = Math.max(pn.x - (px + halfW), px - halfW - (pn.x + pn.w));
    const dy = Math.max(pn.y - (py + halfH), py - halfH - (pn.y + pn.h));
    const rectClear = Math.max(dx, dy);
    if (rectClear < minClear) {
      minClear = rectClear;
    }
  }
  return minClear;
}

function pickClearCubicLabelPoint(
  x0: number,
  y0: number,
  cx1: number,
  cy1: number,
  cx2: number,
  cy2: number,
  x3: number,
  y3: number,
  nodes: PositionedNode[],
  placedLabels: Array<{ x: number; y: number }> = []
): { x: number; y: number } {
  const candidates = [
    0.5,
    0.43,
    0.57,
    0.35,
    0.65,
    0.27,
    0.73,
    0.21,
    0.79,
    0.17,
    0.83,
    0.13,
    0.87,
    0.09,
    0.91,
  ];
  let bestPt = evalCubic(x0, y0, cx1, cy1, cx2, cy2, x3, y3, 0.5);
  let bestScore = -Infinity;

  for (const t of candidates) {
    const pt = evalCubic(x0, y0, cx1, cy1, cx2, cy2, x3, y3, t);
    const nodeClear = minAllNodesClearance(pt.x, pt.y, nodes, 40, 12);
    let labelPenalty = 0;
    for (const pl of placedLabels) {
      if (Math.abs(pt.x - pl.x) < 78 && Math.abs(pt.y - pl.y) < 20) {
        labelPenalty += 8;
      }
    }
    // Return immediately if cleanly inside an open gutter with >= 4px card clearance and zero visible-label overlap
    if (nodeClear >= 4 && labelPenalty === 0) {
      return pt;
    }
    // Never let label-proximity penalty prefer overlapping a member card (nodeClear < 0) over an open gutter
    const cardScore = nodeClear < 0 ? nodeClear * 25 : Math.min(nodeClear, 18);
    const score = cardScore - labelPenalty - Math.abs(t - 0.5) * 2;
    if (score > bestScore) {
      bestScore = score;
      bestPt = pt;
    }
  }
  return bestPt;
}

function nodeStatusStyle(
  node: SwarmTopologyNode,
  isCompletedSwarm: boolean
): {
  dotColor: string;
  pulseDot: boolean;
  badgeColor: string;
  badgeBg: string;
  badgeBorder: string;
  cardBorder: string;
} {
  if (isCompletedSwarm) {
    if (node.displayStatus === 'merged') {
      return {
        dotColor: 'var(--mx-ok)',
        pulseDot: false,
        badgeColor: 'var(--mx-ok-text)',
        badgeBg: 'var(--mx-ok-tint)',
        badgeBorder: 'rgb(var(--mx-ok-rgb) / 0.34)',
        cardBorder: 'rgb(var(--mx-ok-rgb) / 0.28)',
      };
    }
    if (node.displayStatus === 'completed') {
      return {
        dotColor: 'var(--mx-ok)',
        pulseDot: false,
        badgeColor: 'var(--mx-text-secondary)',
        badgeBg: 'var(--mx-surface-inset)',
        badgeBorder: 'var(--mx-border-subtle)',
        cardBorder: 'var(--mx-border-default)',
      };
    }
    return {
      dotColor: 'var(--mx-text-disabled)',
      pulseDot: false,
      badgeColor: 'var(--mx-text-tertiary)',
      badgeBg: 'var(--mx-surface-inset)',
      badgeBorder: 'var(--mx-border-subtle)',
      cardBorder: 'var(--mx-border-subtle)',
    };
  }

  switch (node.displayStatus) {
    case 'working':
      return {
        dotColor: 'var(--mx-ok)',
        pulseDot: true,
        badgeColor: 'var(--mx-ok-text)',
        badgeBg: 'var(--mx-ok-tint)',
        badgeBorder: 'rgb(var(--mx-ok-rgb) / 0.44)',
        cardBorder: 'rgb(var(--mx-ok-rgb) / 0.52)',
      };
    case 'blocked':
      return {
        dotColor: 'var(--mx-warn)',
        pulseDot: false,
        badgeColor: 'var(--mx-warn-text)',
        badgeBg: 'var(--mx-warn-tint)',
        badgeBorder: 'rgb(var(--mx-warn-rgb) / 0.48)',
        cardBorder: 'rgb(var(--mx-warn-rgb) / 0.55)',
      };
    case 'merged':
      return {
        dotColor: 'var(--mx-ok)',
        pulseDot: false,
        badgeColor: 'var(--mx-ok-text)',
        badgeBg: 'var(--mx-ok-tint)',
        badgeBorder: 'rgb(var(--mx-ok-rgb) / 0.36)',
        cardBorder: 'rgb(var(--mx-ok-rgb) / 0.32)',
      };
    case 'external':
      return {
        dotColor: 'var(--mx-accent)',
        pulseDot: false,
        badgeColor: 'var(--mx-accent-text)',
        badgeBg: 'var(--mx-accent-tint)',
        badgeBorder: 'rgb(var(--mx-accent-rgb) / 0.38)',
        cardBorder: 'rgb(var(--mx-accent-rgb) / 0.32)',
      };
    case 'retired':
      return {
        dotColor: 'var(--mx-text-disabled)',
        pulseDot: false,
        badgeColor: 'var(--mx-text-tertiary)',
        badgeBg: 'var(--mx-surface-inset)',
        badgeBorder: 'var(--mx-border-subtle)',
        cardBorder: 'var(--mx-border-subtle)',
      };
    default:
      return {
        dotColor: 'var(--mx-text-tertiary)',
        pulseDot: false,
        badgeColor: 'var(--mx-text-secondary)',
        badgeBg: 'var(--mx-surface-inset)',
        badgeBorder: 'var(--mx-border-subtle)',
        cardBorder: 'var(--mx-border-default)',
      };
  }
}

function computeTopologyLayout(
  tiers: [SwarmTopologyNode[], SwarmTopologyNode[], SwarmTopologyNode[]],
  edges: SwarmTopologyEdge[]
): LayoutModel {
  // Ensure coordinator sits first in tier 0 for deterministic anchor
  const orderedTiers: [SwarmTopologyNode[], SwarmTopologyNode[], SwarmTopologyNode[]] = [
    [...tiers[0]].sort((a, b) => {
      if (a.name === 'coordinator') return -1;
      if (b.name === 'coordinator') return 1;
      return 0;
    }),
    tiers[1],
    tiers[2],
  ];

  const tierOfName = new Map<string, SwarmTopologyTier>();
  for (let t = 0; t < 3; t++) {
    for (const n of orderedTiers[t]) {
      tierOfName.set(n.name, t as SwarmTopologyTier);
    }
  }

  const subColCounts: [number, number, number] = [
    orderedTiers[0].length >= 5 ? 2 : 1,
    orderedTiers[1].length >= 5 ? 2 : 1,
    orderedTiers[2].length >= 5 ? 2 : 1,
  ];
  const anyTwoSubCol = subColCounts.some((c) => c === 2);

  const rowCounts: [number, number, number] = [
    orderedTiers[0].length === 0 ? 0 : Math.ceil(orderedTiers[0].length / subColCounts[0]),
    orderedTiers[1].length === 0 ? 0 : Math.ceil(orderedTiers[1].length / subColCounts[1]),
    orderedTiers[2].length === 0 ? 0 : Math.ceil(orderedTiers[2].length / subColCounts[2]),
  ];
  const maxRows = Math.max(1, rowCounts[0], rowCounts[1], rowCounts[2]);

  const cardW = anyTwoSubCol ? 208 : 220;
  const cardH = maxRows >= 4 ? 90 : 94;
  const rowGap = maxRows >= 4 ? 14 : 16;
  const subColGap = 24;
  const zonePadX = 12;
  const zoneHeaderH = 34;
  const zonePadBottom = 14;
  const emptyZoneW = 152;
  const gutterW = anyTwoSubCol ? 98 : 108;
  const padX = 24;

  // Count cross-tier bypass edges (Tier 0 <-> Tier 2) so we reserve exact top/bottom bus space
  let topBypassTotal = 0;
  let bottomBypassTotal = 0;
  for (const e of edges) {
    const ft = tierOfName.get(e.from);
    const tt = tierOfName.get(e.to);
    if (ft === 0 && tt === 2) topBypassTotal++;
    else if (ft === 2 && tt === 0) bottomBypassTotal++;
  }

  const maxTopLanes = Math.min(topBypassTotal, 6);
  const maxBottomLanes = Math.min(bottomBypassTotal, 6);
  const topBusSpace = maxTopLanes > 0 ? 22 + maxTopLanes * 14 : 0;
  const bottomBusSpace = maxBottomLanes > 0 ? 22 + maxBottomLanes * 14 : 0;
  const padTop = 14 + topBusSpace;
  const padBottom = 16 + bottomBusSpace;

  const contentH = Math.max(114, maxRows * cardH + (maxRows - 1) * rowGap);
  const zoneH = zoneHeaderH + contentH + zonePadBottom;

  const zoneW: [number, number, number] = [0, 0, 0];
  for (let t = 0; t < 3; t++) {
    if (orderedTiers[t].length === 0) {
      zoneW[t] = emptyZoneW;
    } else {
      const sc = subColCounts[t];
      zoneW[t] = zonePadX * 2 + sc * cardW + (sc - 1) * subColGap;
    }
  }

  const zoneX: [number, number, number] = [
    padX,
    padX + zoneW[0] + gutterW,
    padX + zoneW[0] + gutterW + zoneW[1] + gutterW,
  ];
  const width = zoneX[2] + zoneW[2] + padX;
  const height = padTop + zoneH + padBottom;

  const zones: [TierZoneLayout, TierZoneLayout, TierZoneLayout] = [0, 1, 2].map((t) => {
    const tier = t as SwarmTopologyTier;
    return {
      tier,
      code: TIER_META[tier].code,
      title: TIER_META[tier].title,
      emptyLabel: TIER_META[tier].emptyLabel,
      x: zoneX[t],
      y: padTop,
      w: zoneW[t],
      h: zoneH,
      subCols: subColCounts[t],
      nodeCount: orderedTiers[t].length,
    };
  }) as [TierZoneLayout, TierZoneLayout, TierZoneLayout];

  const positionedNodes: PositionedNode[] = [];
  const posByName = new Map<string, PositionedNode>();

  for (let t = 0; t < 3; t++) {
    const list = orderedTiers[t];
    if (list.length === 0) continue;
    const sc = subColCounts[t];
    const leftCount = sc === 2 ? Math.ceil(list.length / 2) : list.length;
    const rightCount = sc === 2 ? list.length - leftCount : 0;

    list.forEach((node, idx) => {
      const subCol = sc === 2 && idx >= leftCount ? 1 : 0;
      const row = subCol === 0 ? idx : idx - leftCount;
      const rowsInCol = subCol === 0 ? leftCount : rightCount;
      const stackH = rowsInCol * cardH + Math.max(0, rowsInCol - 1) * rowGap;
      const startY = padTop + zoneHeaderH + (contentH - stackH) / 2;

      const x = zoneX[t] + zonePadX + subCol * (cardW + subColGap);
      const y = startY + row * (cardH + rowGap);

      const pn: PositionedNode = {
        node,
        x,
        y,
        w: cardW,
        h: cardH,
        cx: x + cardW / 2,
        cy: y + cardH / 2,
        tier: t as SwarmTopologyTier,
        subCol,
        subCols: sc,
        row,
      };
      positionedNodes.push(pn);
      posByName.set(node.name, pn);
    });
  }

  // Build bidirectional lookup & max edge count for line width scaling
  const edgeKeySet = new Set<string>(edges.map((e) => `${e.from}->${e.to}`));
  const maxCount = Math.max(1, ...edges.map((e) => e.count));

  let topBypassIdx = 0;
  let bottomBypassIdx = 0;
  const placedLabels: Array<{ x: number; y: number }> = [];
  const routedEdges: RoutedEdge[] = [];

  for (const edge of edges) {
    const from = posByName.get(edge.from);
    const to = posByName.get(edge.to);
    if (!from || !to) continue;

    const hasReverse = edgeKeySet.has(`${edge.to}->${edge.from}`);
    const isStandby = edge.count === 0;
    const ratio =
      maxCount <= 1 ? 0.35 : Math.min(1, Math.log1p(edge.count) / Math.log1p(Math.max(maxCount, 6)));
    const strokeWidth = isStandby ? 1.25 : Number((1.4 + ratio * 1.8).toFixed(2));
    const tone = verdictToneStyle(edge.lastVerdict);
    const markerTone = verdictMarkerTone(edge.lastVerdict);

    let path = '';
    let labelX = (from.cx + to.cx) / 2;
    let labelY = (from.cy + to.cy) / 2;

    const tierDiff = Math.abs(from.tier - to.tier);

    if (tierDiff === 2) {
      // Cross-tier bypass bus: Tier 0 -> Tier 2 routes cleanly above Tier 1; Tier 2 -> Tier 0 routes below Tier 1
      if (from.tier === 0 && to.tier === 2) {
        const lane = Math.min(topBypassIdx, 5);
        const portStagger = (topBypassIdx % 3) * 4;
        topBypassIdx++;
        const sx = from.x + from.w;
        const sy = from.y + Math.min(22, from.h * 0.25) + portStagger;
        const ex = to.x;
        const ey = to.y + Math.min(22, to.h * 0.25) + portStagger;
        const gx1 = zones[0].x + zones[0].w + 16 + Math.min(lane, 4) * 9;
        const gx2 = zones[2].x - 16 - Math.min(lane, 4) * 9;
        const laneY = zones[1].y - 15 - lane * 14;
        const midX = (gx1 + gx2) / 2;
        path =
          `M ${sx} ${sy} ` +
          `C ${gx1} ${sy}, ${gx1} ${laneY}, ${gx1 + 22} ${laneY} ` +
          `Q ${midX} ${laneY - 5}, ${gx2 - 22} ${laneY} ` +
          `C ${gx2} ${laneY}, ${gx2} ${ey}, ${ex} ${ey}`;
        labelX = midX;
        labelY = laneY - 2.5;
      } else {
        const lane = Math.min(bottomBypassIdx, 5);
        const portStagger = (bottomBypassIdx % 3) * 4;
        bottomBypassIdx++;
        const sx = from.x;
        const sy = from.y + from.h - Math.min(22, from.h * 0.25) - portStagger;
        const ex = to.x + to.w;
        const ey = to.y + to.h - Math.min(22, to.h * 0.25) - portStagger;
        const gx2 = zones[2].x - 16 - Math.min(lane, 4) * 9;
        const gx1 = zones[0].x + zones[0].w + 16 + Math.min(lane, 4) * 9;
        const laneY = zones[1].y + zones[1].h + 15 + lane * 14;
        const midX = (gx1 + gx2) / 2;
        path =
          `M ${sx} ${sy} ` +
          `C ${gx2} ${sy}, ${gx2} ${laneY}, ${gx2 - 22} ${laneY} ` +
          `Q ${midX} ${laneY + 5}, ${gx1 + 22} ${laneY} ` +
          `C ${gx1} ${laneY}, ${gx1} ${ey}, ${ex} ${ey}`;
        labelX = midX;
        labelY = laneY + 2.5;
      }
    } else if (tierDiff === 0) {
      // Intra-tier collaboration edge
      if (from.subCol !== to.subCol) {
        // Between left and right sub-columns inside a 2-subcol tier
        const isForward = from.subCol < to.subCol;
        const sx = isForward ? from.x + from.w : from.x;
        const ex = isForward ? to.x : to.x + to.w;
        const portShift = hasReverse ? (isForward ? 8 : -8) : 0;
        const sy = clamp(from.cy + portShift, from.y + 14, from.y + from.h - 14);
        const ey = clamp(to.cy + portShift, to.y + 14, to.y + to.h - 14);
        const dx = ex - sx;
        const dy = ey - sy;
        const len = Math.hypot(dx, dy) || 1;
        const nx = -dy / len;
        const ny = dx / len;
        const bow = hasReverse ? 14 : 0;
        const ctrlDx = Math.max(16, Math.abs(dx) * 0.45);
        const c1x = sx + (isForward ? ctrlDx : -ctrlDx) + nx * bow;
        const c1y = sy + ny * bow;
        const c2x = ex + (isForward ? -ctrlDx : ctrlDx) + nx * bow;
        const c2y = ey + ny * bow;
        path = `M ${sx} ${sy} C ${c1x} ${c1y}, ${c2x} ${c2y}, ${ex} ${ey}`;
        const pt = pickClearCubicLabelPoint(
          sx,
          sy,
          c1x,
          c1y,
          c2x,
          c2y,
          ex,
          ey,
          positionedNodes,
          placedLabels
        );
        labelX = pt.x;
        labelY = pt.y;
        if (minAllNodesClearance(labelX, labelY, positionedNodes, 40, 12) < 0) {
          // Shift intra-tier cross-subcolumn pill cleanly above/below the card pair into the open margin
          const topGapY = Math.min(from.y, to.y) - 13;
          const bottomGapY = Math.max(from.y + from.h, to.y + to.h) + 13;
          const candTop = minAllNodesClearance(labelX, topGapY, positionedNodes, 40, 11);
          const candBottom = minAllNodesClearance(labelX, bottomGapY, positionedNodes, 40, 11);
          if (candTop >= 0 || candBottom >= 0) {
            labelY = candTop >= candBottom ? topGapY : bottomGapY;
          } else {
            // Middle row flanked above and below: place pill into the open outer inter-tier gutter beside the pair
            const outerLeftX = zones[from.tier].x - 46;
            const outerRightX = zones[from.tier].x + zones[from.tier].w + 46;
            const useLeft =
              from.tier === 2 ||
              (from.tier === 1 &&
                minAllNodesClearance(outerLeftX, labelY, positionedNodes, 38, 11) >=
                  minAllNodesClearance(outerRightX, labelY, positionedNodes, 38, 11));
            labelX = useLeft ? outerLeftX : outerRightX;
          }
        }
      } else {
        // Same column vertical peers: center the arc apex right inside the adjacent inter-tier gutter (gutterW >= 98px)
        const isDown = from.row < to.row;
        const useRightSide =
          from.tier === 0
            ? true
            : from.tier === 2
            ? false
            : from.subCols === 2
            ? from.subCol === 1
            : isDown;

        // For cubic Bezier with symmetric control X, apex offset at t=0.5 is 0.75 * arcOffset -> lands at gutterW / 2 (>= 49px from both tiers)
        const gutterApex = Math.round(gutterW * 0.5);
        const baseArc = Math.round(gutterApex / 0.75);
        const arcOffset = hasReverse ? (isDown ? baseArc - 4 : baseArc + 8) : baseArc;
        const sx = useRightSide ? from.x + from.w : from.x;
        const ex = useRightSide ? to.x + to.w : to.x;
        const portShift = hasReverse ? (isDown ? 7 : -7) : 0;
        const sy = clamp(from.cy + portShift, from.y + 14, from.y + from.h - 14);
        const ey = clamp(to.cy - portShift, to.y + 14, to.y + to.h - 14);
        const ctrlX = useRightSide ? Math.max(sx, ex) + arcOffset : Math.min(sx, ex) - arcOffset;

        path = `M ${sx} ${sy} C ${ctrlX} ${sy}, ${ctrlX} ${ey}, ${ex} ${ey}`;
        const labelT = hasReverse ? (isDown ? 0.42 : 0.58) : 0.5;
        const pt = evalCubic(sx, sy, ctrlX, sy, ctrlX, ey, ex, ey, labelT);
        labelX = pt.x;
        labelY = pt.y;
      }
    } else {
      // Adjacent tiers (Tier 0 <-> Tier 1, Tier 1 <-> Tier 2) with bidirectional normal offset
      const isForward = from.tier < to.tier;
      const sx = isForward ? from.x + from.w : from.x;
      const ex = isForward ? to.x : to.x + to.w;
      const portShift = hasReverse ? (isForward ? 8 : -8) : 0;
      const sy = clamp(from.cy + portShift, from.y + 14, from.y + from.h - 14);
      const ey = clamp(to.cy + portShift, to.y + 14, to.y + to.h - 14);

      const dx = ex - sx;
      const dy = ey - sy;
      const len = Math.hypot(dx, dy) || 1;
      // Left-hand unit normal: automatically shifts A->B and B->A to opposite sides
      const nx = -dy / len;
      const ny = dx / len;
      const crossesSubCol =
        (from.tier === 0 && to.tier === 1 && to.subCols === 2 && to.subCol === 1) ||
        (to.tier === 0 && from.tier === 1 && from.subCols === 2 && from.subCol === 1) ||
        (from.tier === 2 && to.tier === 1 && to.subCols === 2 && to.subCol === 0) ||
        (to.tier === 2 && from.tier === 1 && from.subCols === 2 && from.subCol === 0);
      const midCanvasY = padTop + zoneH / 2;
      const subColBowY =
        !hasReverse && crossesSubCol ? ((sy + ey) / 2 < midCanvasY ? -22 : 22) : 0;
      const bow = hasReverse ? 22 : 0;

      const ctrlDx = Math.max(38, Math.abs(dx) * 0.42);
      const c1x = sx + (isForward ? ctrlDx : -ctrlDx) + nx * bow;
      const c1y = sy + ny * bow + subColBowY;
      const c2x = ex + (isForward ? -ctrlDx : ctrlDx) + nx * bow;
      const c2y = ey + ny * bow + subColBowY;

      path = `M ${sx} ${sy} C ${c1x} ${c1y}, ${c2x} ${c2y}, ${ex} ${ey}`;
      const pt = pickClearCubicLabelPoint(
        sx,
        sy,
        c1x,
        c1y,
        c2x,
        c2y,
        ex,
        ey,
        positionedNodes,
        placedLabels
      );
      labelX = pt.x;
      labelY = pt.y;
    }

    if (!isStandby && (edge.isActiveFlow || edge.isLatestHop)) {
      placedLabels.push({ x: labelX, y: labelY });
    }
    routedEdges.push({
      edge,
      path,
      labelX,
      labelY,
      strokeWidth,
      tone,
      markerTone,
      isStandby,
    });
  }

  return {
    width,
    height,
    zones,
    positionedNodes,
    routedEdges,
  };
}

export const SwarmTopologyGraph: React.FC<SwarmTopologyGraphProps> = ({
  detail,
  enrichedMessages,
  quotaByNodeProv,
  selectedMemberFilter,
  pairFilter,
  onSelectMemberFilter,
  onSelectPairFilter,
  onInspectMember,
  onJumpSeq,
  defaultExpanded = true,
}) => {
  const rawUid = useId();
  const uid = rawUid.replace(/[^a-zA-Z0-9_-]/g, '');

  const [expanded, setExpanded] = useState<boolean>(defaultExpanded);
  const [showRetiredSwarmId, setShowRetiredSwarmId] = useState<string | null>(null);
  const [hoveredEdgeId, setHoveredEdgeId] = useState<string | null>(null);
  const [hoveredNodeName, setHoveredNodeName] = useState<string | null>(null);

  const showRetired = showRetiredSwarmId === detail.swarm.swarm_id;

  const graph = useMemo(
    () => buildSwarmTopologyGraph(detail, enrichedMessages, quotaByNodeProv, showRetired),
    [detail, enrichedMessages, quotaByNodeProv, showRetired]
  );

  const layout = useMemo(
    () => computeTopologyLayout(graph.tiers, graph.edges),
    [graph.tiers, graph.edges]
  );

  const hostCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const n of graph.nodes) {
      const host = n.nodeId || 'unknown';
      counts.set(host, (counts.get(host) || 0) + 1);
    }
    return Array.from(counts.entries()).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  }, [graph.nodes]);

  const activeHoveredEdge = useMemo(
    () => (hoveredEdgeId ? graph.edges.find((e) => e.id === hoveredEdgeId) ?? null : null),
    [graph.edges, hoveredEdgeId]
  );

  const activeHoveredNode = useMemo(
    () => (hoveredNodeName ? graph.nodes.find((n) => n.name === hoveredNodeName) ?? null : null),
    [graph.nodes, hoveredNodeName]
  );

  const selectedPairLatestEdge = useMemo(() => {
    if (!pairFilter) return null;
    const matching = graph.edges.filter((e) => edgeMatchesPair(e, pairFilter));
    if (matching.length === 0) return null;
    return matching.reduce((best, cur) => (cur.lastSeq >= best.lastSeq ? cur : best), matching[0]);
  }, [graph.edges, pairFilter]);

  const selectedMemberLow = selectedMemberFilter.trim().toLowerCase();

  // Compute connected sets for hover/selection highlighting
  const highlightState = useMemo(() => {
    const activeEdgeIds = new Set<string>();
    const activeNodeNames = new Set<string>();
    let hasFocus = false;

    if (activeHoveredEdge) {
      hasFocus = true;
      activeEdgeIds.add(activeHoveredEdge.id);
      activeNodeNames.add(activeHoveredEdge.from.toLowerCase());
      activeNodeNames.add(activeHoveredEdge.to.toLowerCase());
    } else if (activeHoveredNode) {
      hasFocus = true;
      const hLow = activeHoveredNode.name.toLowerCase();
      activeNodeNames.add(hLow);
      for (const e of graph.edges) {
        if (e.from.toLowerCase() === hLow || e.to.toLowerCase() === hLow) {
          activeEdgeIds.add(e.id);
          activeNodeNames.add(e.from.toLowerCase());
          activeNodeNames.add(e.to.toLowerCase());
        }
      }
    } else if (pairFilter) {
      hasFocus = true;
      activeNodeNames.add(pairFilter.a.toLowerCase());
      activeNodeNames.add(pairFilter.b.toLowerCase());
      for (const e of graph.edges) {
        if (edgeMatchesPair(e, pairFilter)) {
          activeEdgeIds.add(e.id);
        }
      }
    } else if (selectedMemberLow) {
      hasFocus = true;
      activeNodeNames.add(selectedMemberLow);
      for (const e of graph.edges) {
        if (
          e.from.toLowerCase() === selectedMemberLow ||
          e.to.toLowerCase() === selectedMemberLow
        ) {
          activeEdgeIds.add(e.id);
          activeNodeNames.add(e.from.toLowerCase());
          activeNodeNames.add(e.to.toLowerCase());
        }
      }
    }

    return { hasFocus, activeEdgeIds, activeNodeNames };
  }, [activeHoveredEdge, activeHoveredNode, graph.edges, pairFilter, selectedMemberLow]);

  // Compute visible midpoint pills with anti-overlap vertical nudging
  const visiblePills = useMemo(() => {
    const raw = layout.routedEdges
      .filter((re) => {
        const isHovered = activeHoveredEdge?.id === re.edge.id;
        const isPair = edgeMatchesPair(re.edge, pairFilter);
        if (re.isStandby) return isHovered;
        return re.edge.isActiveFlow || re.edge.isLatestHop || isHovered || isPair;
      })
      .map((re) => ({
        re,
        x: clamp(re.labelX, 46, Math.max(46, layout.width - 46)),
        y: clamp(re.labelY, 14, Math.max(14, layout.height - 14)),
        isEmphasized:
          activeHoveredEdge?.id === re.edge.id || edgeMatchesPair(re.edge, pairFilter),
      }))
      .sort((a, b) => a.y - b.y || a.x - b.x);

    for (let pass = 0; pass < 2; pass++) {
      for (let i = 1; i < raw.length; i++) {
        for (let j = 0; j < i; j++) {
          const dx = Math.abs(raw[i].x - raw[j].x);
          const dy = Math.abs(raw[i].y - raw[j].y);
          if (dx < 84 && dy < 22) {
            const shift = (22 - dy) / 2 + 1;
            const candJY = clamp(raw[j].y - shift, 14, Math.max(14, layout.height - 14));
            const candIY = clamp(raw[i].y + shift, 14, Math.max(14, layout.height - 14));
            if (
              minAllNodesClearance(raw[j].x, candJY, layout.positionedNodes, 38, 10) >=
              Math.min(0, minAllNodesClearance(raw[j].x, raw[j].y, layout.positionedNodes, 38, 10))
            ) {
              raw[j].y = candJY;
            }
            if (
              minAllNodesClearance(raw[i].x, candIY, layout.positionedNodes, 38, 10) >=
              Math.min(0, minAllNodesClearance(raw[i].x, raw[i].y, layout.positionedNodes, 38, 10))
            ) {
              raw[i].y = candIY;
            }
          }
        }
      }
    }
    return raw;
  }, [
    activeHoveredEdge,
    layout.height,
    layout.positionedNodes,
    layout.routedEdges,
    layout.width,
    pairFilter,
  ]);

  const handleToggleNode = (name: string) => {
    if (pairFilter) {
      onSelectPairFilter(null);
    }
    const isSame = selectedMemberLow === name.toLowerCase();
    onSelectMemberFilter(isSame ? '' : name);
  };

  const handleToggleEdge = (edge: SwarmTopologyEdge) => {
    if (edgeMatchesPair(edge, pairFilter)) {
      onSelectPairFilter(null);
    } else {
      if (selectedMemberFilter) {
        onSelectMemberFilter('');
      }
      onSelectPairFilter({ a: edge.from, b: edge.to });
    }
  };

  // Baton capsule visual tokens
  const batonVisual = useMemo(() => {
    if (graph.isCompletedSwarm) {
      return {
        color: 'var(--mx-ok-text)',
        bg: 'var(--mx-ok-tint)',
        border: 'rgb(var(--mx-ok-rgb) / 0.42)',
        pulse: false,
      };
    }
    switch (graph.baton.state) {
      case 'working':
        return {
          color: 'var(--mx-ok-text)',
          bg: 'var(--mx-ok-tint)',
          border: 'rgb(var(--mx-ok-rgb) / 0.45)',
          pulse: true,
        };
      case 'attention':
        return {
          color: 'var(--mx-warn-text)',
          bg: 'var(--mx-warn-tint)',
          border: 'rgb(var(--mx-warn-rgb) / 0.46)',
          pulse: false,
        };
      case 'awaiting_coordinator':
        return {
          color: 'var(--mx-accent-text)',
          bg: 'var(--mx-accent-tint)',
          border: 'rgb(var(--mx-accent-rgb) / 0.40)',
          pulse: false,
        };
      default:
        return {
          color: 'var(--mx-text-secondary)',
          bg: 'var(--mx-surface-inset)',
          border: 'var(--mx-border-default)',
          pulse: false,
        };
    }
  }, [graph.baton.state, graph.isCompletedSwarm]);

  const statusInspectEdge = activeHoveredEdge || (!activeHoveredNode ? selectedPairLatestEdge : null);
  const activeEdgesCount = graph.edges.filter((e) => e.count > 0).length;

  const renderBatonCapsule = (compact = false) => {
    const canJump = graph.baton.refSeq != null && graph.baton.refSeq > 0;
    const content = (
      <>
        {graph.isCompletedSwarm ? (
          <>
            <CheckCircle2 size={11} className="shrink-0" />
            <span className="font-semibold shrink-0">已结项归档</span>
            {canJump && <span className="opacity-80 shrink-0">#{graph.baton.refSeq}</span>}
          </>
        ) : (
          <>
            <span
              className={`w-1.5 h-1.5 rounded-full shrink-0 ${batonVisual.pulse ? 'animate-pulse' : ''}`}
              style={{ backgroundColor: batonVisual.color }}
            />
            <span className={compact ? 'truncate max-w-[260px]' : 'truncate max-w-[360px]'}>
              {graph.baton.headline}
            </span>
          </>
        )}
      </>
    );

    const commonCls =
      'h-6 px-2 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1.5 min-w-0 max-w-full transition-opacity';
    const commonStyle: React.CSSProperties = {
      backgroundColor: batonVisual.bg,
      borderColor: batonVisual.border,
      color: batonVisual.color,
    };

    if (canJump && graph.baton.refSeq != null) {
      const targetSeq = graph.baton.refSeq;
      return (
        <button
          type="button"
          onClick={() => onJumpSeq(targetSeq)}
          className={`${commonCls} hover:opacity-90 cursor-pointer`}
          style={commonStyle}
          title={`${graph.baton.headline}（点击跳转至 #${targetSeq}）`}
        >
          {content}
        </button>
      );
    }

    return (
      <span className={commonCls} style={commonStyle} title={graph.baton.headline}>
        {content}
      </span>
    );
  };

  return (
    <section
      className="mx-panel overflow-hidden"
      aria-label="工作群协作拓扑"
    >
      <div className="mx-corners" />

      {/* Local scoped animation for active/latest SVG edge flow pulse */}
      <style>{`
        @keyframes mx-swarm-edge-dash-${uid} {
          from { stroke-dashoffset: 32; }
          to { stroke-dashoffset: 0; }
        }
        .mx-swarm-flow-active-${uid} {
          animation: mx-swarm-edge-dash-${uid} 1.05s linear infinite;
        }
        .mx-swarm-flow-latest-${uid} {
          animation: mx-swarm-edge-dash-${uid} 2.2s linear infinite;
        }
        @media (prefers-reduced-motion: reduce) {
          .mx-swarm-flow-active-${uid},
          .mx-swarm-flow-latest-${uid} {
            animation: none !important;
          }
        }
      `}</style>

      {/* Top Header Strip: Title, Baton Capsule, Host Distribution, Filters, Retired Toggle & Collapse */}
      <div
        className="px-3 py-2 border-b flex flex-wrap items-center justify-between gap-2"
        style={{
          backgroundColor: 'var(--mx-surface)',
          borderColor: 'var(--mx-border-subtle)',
        }}
      >
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          <div className="inline-flex items-center gap-1.5 shrink-0">
            <Network size={13} style={{ color: 'var(--mx-accent-text)' }} />
            <span
              className="mx-mono text-[11.5px] font-semibold tracking-wide"
              style={{ color: 'var(--mx-text-primary)' }}
            >
              工作群协作拓扑
            </span>
            <span
              className="mx-mono text-[10px] px-1.5 py-[0.5px] rounded-[2px]"
              style={{
                backgroundColor: 'var(--mx-surface-inset)',
                color: 'var(--mx-text-tertiary)',
              }}
            >
              {graph.nodes.length} 成员 · {activeEdgesCount} 边
            </span>
          </div>

          {renderBatonCapsule(false)}

          {hostCounts.length > 0 && (
            <div className="flex flex-wrap items-center gap-1">
              {hostCounts.map(([host, count]) => (
                <span
                  key={host}
                  className="h-5 px-1.5 rounded-[3px] border mx-mono text-[10px] inline-flex items-center gap-1"
                  style={{
                    backgroundColor: 'var(--mx-surface-inset)',
                    borderColor: 'var(--mx-border-subtle)',
                    color: 'var(--mx-text-secondary)',
                  }}
                  title={`主机 ${host} 上分布 ${count} 个协作节点`}
                >
                  <Server size={9.5} style={{ color: 'var(--mx-text-tertiary)' }} />
                  <span>
                    {host} × {count}
                  </span>
                </span>
              ))}
            </div>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-1.5 shrink-0">
          {pairFilter && (
            <button
              type="button"
              onClick={() => onSelectPairFilter(null)}
              className="h-6 px-2 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1 hover:opacity-90"
              style={{
                backgroundColor: 'var(--mx-accent-tint)',
                borderColor: 'rgb(var(--mx-accent-rgb) / 0.45)',
                color: 'var(--mx-accent-text)',
              }}
              title="清除对话边双向筛选"
            >
              <span>
                对话筛选: @{pairFilter.a} ↔ @{pairFilter.b}
              </span>
              <X size={11} />
            </button>
          )}

          {selectedMemberFilter && (
            <button
              type="button"
              onClick={() => onSelectMemberFilter('')}
              className="h-6 px-2 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1 hover:opacity-90"
              style={{
                backgroundColor: 'var(--mx-accent-tint)',
                borderColor: 'rgb(var(--mx-accent-rgb) / 0.45)',
                color: 'var(--mx-accent-text)',
              }}
              title="清除成员筛选"
            >
              <span>成员筛选: @{selectedMemberFilter}</span>
              <X size={11} />
            </button>
          )}

          {(graph.retiredHiddenCount > 0 || showRetired) && (
            <button
              type="button"
              onClick={() =>
                setShowRetiredSwarmId(showRetired ? null : detail.swarm.swarm_id)
              }
              className="h-6 px-2 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1 hover:opacity-90"
              style={{
                backgroundColor: showRetired
                  ? 'var(--mx-surface-raised)'
                  : 'var(--mx-surface-inset)',
                borderColor: showRetired
                  ? 'var(--mx-border-strong)'
                  : 'var(--mx-border-default)',
                color: showRetired ? 'var(--mx-text-primary)' : 'var(--mx-text-secondary)',
              }}
              title={showRetired ? '隐藏已退役成员' : '在拓扑图中展示已退役成员'}
            >
              {showRetired ? <EyeOff size={11} /> : <Eye size={11} />}
              <span>
                {showRetired
                  ? '隐藏已退役'
                  : `显示已退役 (${graph.retiredHiddenCount})`}
              </span>
            </button>
          )}

          <button
            type="button"
            onClick={() => setExpanded((v) => !v)}
            className="h-6 px-2 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1 hover:opacity-90"
            style={{
              backgroundColor: 'var(--mx-surface-raised)',
              borderColor: 'var(--mx-border-default)',
              color: 'var(--mx-text-secondary)',
            }}
            aria-expanded={expanded}
          >
            {expanded ? (
              <>
                <ChevronUp size={11} />
                <span>折叠紧凑条</span>
              </>
            ) : (
              <>
                <ChevronDown size={11} />
                <span>展开拓扑图</span>
              </>
            )}
          </button>
        </div>
      </div>

      {/* Body: Expanded Interactive SVG Directed Topology OR Collapsed Single-Row Compact Strip */}
      {graph.nodes.length === 0 ? (
        <div
          className="px-4 py-6 text-center mx-mono text-[11.5px]"
          style={{
            backgroundColor: 'var(--mx-bg-canvas)',
            color: 'var(--mx-text-tertiary)',
          }}
        >
          当前工作群暂无可见成员
        </div>
      ) : expanded ? (
        <>
          <div
            className="relative overflow-x-auto"
            style={{ backgroundColor: 'var(--mx-bg-canvas)' }}
          >
            <div
              className="relative mx-auto select-none"
              style={{ width: layout.width, height: layout.height }}
              onMouseLeave={() => {
                setHoveredEdgeId(null);
                setHoveredNodeName(null);
              }}
            >
              {/* Layer 1: SVG Telemetry Grid, Tier Zones & Directed Bezier Edges */}
              <svg
                width={layout.width}
                height={layout.height}
                viewBox={`0 0 ${layout.width} ${layout.height}`}
                className="block"
                role="img"
                aria-label="工作群三层有向协作拓扑图"
              >
                <defs>
                  <pattern
                    id={`${uid}-dotgrid`}
                    width="18"
                    height="18"
                    patternUnits="userSpaceOnUse"
                  >
                    <circle cx="1.5" cy="1.5" r="0.85" fill="var(--mx-grid)" />
                  </pattern>

                  {(
                    [
                      ['ok', 'var(--mx-ok)'],
                      ['warn', 'var(--mx-warn)'],
                      ['accent', 'var(--mx-accent)'],
                      ['muted', 'var(--mx-text-secondary)'],
                    ] as const
                  ).map(([toneKey, fillColor]) => (
                    <marker
                      key={toneKey}
                      id={`${uid}-arrow-${toneKey}`}
                      viewBox="0 0 10 8"
                      refX="8.5"
                      refY="4"
                      markerWidth="7.5"
                      markerHeight="6.5"
                      markerUnits="userSpaceOnUse"
                      orient="auto"
                    >
                      <path d="M 0.5 0.75 L 9.2 4 L 0.5 7.25 L 2.4 4 Z" fill={fillColor} />
                    </marker>
                  ))}
                </defs>

                {/* Subtle telemetry dot matrix backdrop */}
                <rect
                  x={0}
                  y={0}
                  width={layout.width}
                  height={layout.height}
                  fill={`url(#${uid}-dotgrid)`}
                />

                {/* Three Architectural Tier Column Backdrops */}
                {layout.zones.map((z) => (
                  <g key={z.tier}>
                    <rect
                      x={z.x}
                      y={z.y}
                      width={z.w}
                      height={z.h}
                      rx={6}
                      fill="var(--mx-surface)"
                      fillOpacity={z.nodeCount === 0 ? 0.35 : 0.62}
                      stroke={
                        z.nodeCount === 0
                          ? 'var(--mx-border-subtle)'
                          : 'var(--mx-border-default)'
                      }
                      strokeWidth={1}
                      strokeDasharray={z.nodeCount === 0 ? '4 4' : undefined}
                    />
                    {/* Tier Header Strip */}
                    <text
                      x={z.x + 11}
                      y={z.y + 19}
                      fill="var(--mx-accent-text)"
                      fontSize="9.5"
                      fontWeight={600}
                      fontFamily="JetBrains Mono, Geist Mono, SF Mono, ui-monospace, monospace"
                    >
                      {z.code}
                    </text>
                    <text
                      x={z.x + 29}
                      y={z.y + 19}
                      fill="var(--mx-text-secondary)"
                      fontSize="10.5"
                      fontWeight={600}
                      fontFamily="Geist, Inter, PingFang SC, Microsoft YaHei UI, system-ui, sans-serif"
                    >
                      {z.title}
                    </text>
                    <text
                      x={z.x + z.w - 11}
                      y={z.y + 19}
                      textAnchor="end"
                      fill="var(--mx-text-tertiary)"
                      fontSize="9.5"
                      fontFamily="JetBrains Mono, Geist Mono, SF Mono, ui-monospace, monospace"
                    >
                      {z.nodeCount}
                    </text>
                    <line
                      x1={z.x + 10}
                      y1={z.y + 27}
                      x2={z.x + z.w - 10}
                      y2={z.y + 27}
                      stroke="var(--mx-border-subtle)"
                      strokeWidth={1}
                    />

                    {z.nodeCount === 0 && (
                      <text
                        x={z.x + z.w / 2}
                        y={z.y + z.h / 2 + 12}
                        textAnchor="middle"
                        fill="var(--mx-text-tertiary)"
                        fontSize="10.5"
                        fontFamily="JetBrains Mono, Geist Mono, ui-monospace, monospace"
                      >
                        {z.emptyLabel}
                      </text>
                    )}
                  </g>
                ))}

                {/* Directed Bezier Collaboration Edges */}
                {layout.routedEdges.map((re) => {
                  const isHovered = activeHoveredEdge?.id === re.edge.id;
                  const isPairSelected = edgeMatchesPair(re.edge, pairFilter);
                  const isFocused = highlightState.activeEdgeIds.has(re.edge.id);
                  const isDimmed = highlightState.hasFocus && !isFocused;
                  const showPulse =
                    !graph.isCompletedSwarm &&
                    !re.isStandby &&
                    (re.edge.isActiveFlow || re.edge.isLatestHop);

                  const groupOpacity = isDimmed
                    ? 0.14
                    : re.isStandby
                    ? isHovered
                      ? 0.82
                      : 0.40
                    : 1;

                  const strokeOpacity =
                    isHovered || isPairSelected ? 1 : showPulse ? 0.92 : 0.72;

                  const effectiveWidth =
                    isHovered || isPairSelected ? re.strokeWidth + 0.75 : re.strokeWidth;

                  return (
                    <g key={re.edge.id}>
                      {/* Visual edge group: dimming applies uniformly to both Bezier curve and arrow <marker> */}
                      <g
                        opacity={groupOpacity}
                        style={{ transition: 'opacity 140ms ease' }}
                        pointerEvents="none"
                      >
                        {/* Soft halo underlay for active flow, latest hop, hover, or selected pair */}
                        {(showPulse || isHovered || isPairSelected) && !isDimmed && (
                          <path
                            d={re.path}
                            fill="none"
                            stroke={re.tone.color}
                            strokeWidth={effectiveWidth + 4.5}
                            strokeOpacity={isHovered || isPairSelected ? 0.24 : 0.14}
                            strokeLinecap="round"
                          />
                        )}

                        {/* Base directed curve with verdict-colored arrow marker */}
                        <path
                          d={re.path}
                          fill="none"
                          stroke={re.tone.color}
                          strokeWidth={effectiveWidth}
                          strokeOpacity={strokeOpacity}
                          strokeDasharray={re.isStandby ? '4 4' : undefined}
                          strokeLinecap="round"
                          markerEnd={`url(#${uid}-arrow-${re.markerTone})`}
                        />

                        {/* Animated flowing dashed pulse overlay for active flow / latest hop */}
                        {showPulse && !isDimmed && (
                          <path
                            d={re.path}
                            fill="none"
                            stroke={re.tone.color}
                            strokeWidth={effectiveWidth + 0.6}
                            strokeOpacity={re.edge.isActiveFlow ? 0.95 : 0.72}
                            strokeDasharray="6 10"
                            strokeLinecap="round"
                            className={
                              re.edge.isActiveFlow
                                ? `mx-swarm-flow-active-${uid}`
                                : `mx-swarm-flow-latest-${uid}`
                            }
                          />
                        )}
                      </g>

                      {/* Wide transparent hit area for effortless edge hover & click */}
                      <path
                        d={re.path}
                        fill="none"
                        stroke="transparent"
                        strokeWidth={14}
                        style={{ cursor: 'pointer', pointerEvents: 'stroke' }}
                        onMouseEnter={() => {
                          setHoveredNodeName(null);
                          setHoveredEdgeId(re.edge.id);
                        }}
                        onMouseLeave={() =>
                          setHoveredEdgeId((prev) => (prev === re.edge.id ? null : prev))
                        }
                        onClick={() => handleToggleEdge(re.edge)}
                      />
                    </g>
                  );
                })}
              </svg>

              {/* Layer 2: Positioned Member Cards */}
              {layout.positionedNodes.map((pn) => {
                const { node } = pn;
                const nodeLow = node.name.toLowerCase();
                const fam = familyBadgeStyle(node.modelFamily);
                const st = nodeStatusStyle(node, graph.isCompletedSwarm);

                const isSelected = selectedMemberLow === nodeLow;
                const isPairEnd = nodeInPair(node.name, pairFilter);
                const isHovered = activeHoveredNode?.name === node.name;
                const isDimmed =
                  highlightState.hasFocus && !highlightState.activeNodeNames.has(nodeLow);
                const isExternalPeer = node.driver === 'attach' && node.name !== 'coordinator';
                const showInspectBtn = node.hasDiff || node.name !== 'coordinator';
                const showLiveQuota = !graph.isCompletedSwarm && node.quotaPct != null;

                let borderColor = st.cardBorder;
                let boxShadow: string | undefined = 'var(--mx-card-shadow)';
                if (isSelected || isPairEnd) {
                  borderColor = 'var(--mx-accent)';
                  boxShadow = '0 0 0 1px rgb(var(--mx-accent-rgb) / 0.45)';
                } else if (isHovered) {
                  borderColor = 'var(--mx-border-strong)';
                  boxShadow = 'var(--mx-raised-shadow)';
                } else if (node.holdsBaton && !graph.isCompletedSwarm) {
                  borderColor =
                    node.displayStatus === 'working'
                      ? 'var(--mx-ok)'
                      : 'rgb(var(--mx-accent-rgb) / 0.58)';
                  boxShadow =
                    node.displayStatus === 'working'
                      ? '0 0 0 1px rgb(var(--mx-ok-rgb) / 0.35)'
                      : '0 0 0 1px rgb(var(--mx-accent-rgb) / 0.30)';
                }

                return (
                  <div
                    key={node.name}
                    role="button"
                    tabIndex={0}
                    onClick={() => handleToggleNode(node.name)}
                    onKeyDown={(e) => {
                      if (e.target !== e.currentTarget) return;
                      if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault();
                        handleToggleNode(node.name);
                      }
                    }}
                    onMouseEnter={() => {
                      setHoveredEdgeId(null);
                      setHoveredNodeName(node.name);
                    }}
                    onMouseLeave={() =>
                      setHoveredNodeName((prev) => (prev === node.name ? null : prev))
                    }
                    className="rounded-[5px] border px-2.5 py-2 flex flex-col justify-between cursor-pointer transition-all focus:outline-none"
                    style={{
                      position: 'absolute',
                      left: pn.x,
                      top: pn.y,
                      width: pn.w,
                      height: pn.h,
                      zIndex: isHovered || isSelected ? 15 : 10,
                      backgroundColor: 'var(--mx-surface-raised)',
                      backgroundImage:
                        isSelected || isPairEnd
                          ? 'linear-gradient(135deg, var(--mx-accent-tint), transparent 72%)'
                          : undefined,
                      borderColor,
                      boxShadow,
                      opacity: isDimmed ? 0.42 : node.displayStatus === 'retired' ? 0.72 : 1,
                    }}
                    title={`@${node.name} (${node.role}) · ${node.nodeId} · ${node.displayStatusLabel}${
                      node.historicalNote && graph.isCompletedSwarm
                        ? ` · ${node.historicalNote}`
                        : ''
                    } — 点击按成员筛选黑板`}
                  >
                    {/* Row 1: Status dot + @name + baton marker + independent Diff button */}
                    <div className="flex items-center justify-between gap-1.5 min-w-0">
                      <div className="flex items-center gap-1.5 min-w-0">
                        <span
                          className={`w-2 h-2 rounded-full shrink-0 ${
                            st.pulseDot ? 'animate-pulse' : ''
                          }`}
                          style={{ backgroundColor: st.dotColor }}
                        />
                        <span
                          className="mx-mono text-[11.5px] font-semibold truncate"
                          style={{ color: 'var(--mx-text-primary)' }}
                        >
                          @{node.name}
                        </span>
                        {node.holdsBaton && !graph.isCompletedSwarm && (
                          <span
                            className="shrink-0 inline-flex items-center"
                            style={{
                              color:
                                node.displayStatus === 'working'
                                  ? 'var(--mx-ok-text)'
                                  : 'var(--mx-accent-text)',
                            }}
                            title="当前持球成员"
                          >
                            <Zap size={10.5} />
                          </span>
                        )}
                        {isExternalPeer && (
                          <span
                            className="shrink-0 inline-flex items-center"
                            style={{ color: 'var(--mx-accent-text)' }}
                            title="外部交互会话挂载"
                          >
                            <Link2 size={10} />
                          </span>
                        )}
                      </div>

                      {showInspectBtn && (
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            onInspectMember(node.name);
                          }}
                          onKeyDown={(e) => {
                            e.stopPropagation();
                          }}
                          className="w-5 h-5 rounded-[3px] border inline-flex items-center justify-center shrink-0 hover:opacity-90 transition-opacity"
                          style={{
                            backgroundColor: node.hasDiff
                              ? 'var(--mx-ok-tint)'
                              : 'var(--mx-surface-inset)',
                            borderColor: node.hasDiff
                              ? 'rgb(var(--mx-ok-rgb) / 0.42)'
                              : 'var(--mx-border-subtle)',
                            color: node.hasDiff ? 'var(--mx-ok-text)' : 'var(--mx-text-tertiary)',
                          }}
                          title={
                            node.hasDiff
                              ? `检视 @${node.name} 切片 Diff (+${node.insertions}/-${node.deletions}, ${node.filesCount} 文件)`
                              : `检视 @${node.name} 执行日志与模型切换`
                          }
                          aria-label={`检视 ${node.name} 的代码改动与日志`}
                        >
                          <FileCode size={11} />
                        </button>
                      )}
                    </div>

                    {/* Row 2: Model family badge + modelShort + nodeId (+ active quota only if non-completed) */}
                    <div className="flex items-center justify-between gap-1 min-w-0 mx-mono text-[9.5px]">
                      <div className="flex items-center gap-1 min-w-0">
                        <span
                          className="px-1 py-[0.5px] rounded-[2px] font-semibold shrink-0"
                          style={{ backgroundColor: fam.bg, color: fam.color }}
                        >
                          {fam.label}
                        </span>
                        <span
                          className="truncate"
                          style={{ color: 'var(--mx-text-secondary)' }}
                          title={node.member.provider_model || node.modelShort}
                        >
                          {node.modelShort}
                        </span>
                      </div>

                      <div className="flex items-center gap-1 shrink-0">
                        <span style={{ color: 'var(--mx-text-tertiary)' }}>{node.nodeId}</span>
                        {showLiveQuota && node.quotaPct != null && (
                          <span
                            className="px-1 py-[0.5px] rounded-[2px]"
                            style={{
                              backgroundColor: node.showQuotaAlarm
                                ? 'var(--mx-crit-tint)'
                                : node.quotaPct < 15
                                ? 'var(--mx-warn-tint)'
                                : 'var(--mx-surface-inset)',
                              color: node.showQuotaAlarm
                                ? 'var(--mx-crit-text)'
                                : node.quotaPct < 15
                                ? 'var(--mx-warn-text)'
                                : 'var(--mx-text-tertiary)',
                            }}
                            title={`当前节点模型剩余配额 ${node.quotaPct.toFixed(1)}%`}
                          >
                            {node.quotaPct.toFixed(0)}%
                          </span>
                        )}
                      </div>
                    </div>

                    {/* Row 3: Status label + Diff stat (+ins/-del) + Sent/Recv counters */}
                    <div className="flex items-center justify-between gap-1 min-w-0 mx-mono text-[9.5px]">
                      <span
                        className="px-1.5 py-[0.5px] rounded-[2px] border truncate min-w-0"
                        style={{
                          backgroundColor: st.badgeBg,
                          borderColor: st.badgeBorder,
                          color: st.badgeColor,
                        }}
                        title={node.displayStatusLabel}
                      >
                        {node.displayStatusLabel}
                      </span>

                      <div className="flex items-center gap-1.5 shrink-0">
                        {node.hasDiff && (
                          <span
                            className="inline-flex items-center gap-[2px]"
                            title={`改动 ${node.filesCount} 个文件：+${node.insertions} / -${node.deletions}`}
                          >
                            <span style={{ color: 'var(--mx-ok-text)' }}>+{node.insertions}</span>
                            <span style={{ color: 'var(--mx-text-tertiary)' }}>/</span>
                            <span style={{ color: 'var(--mx-crit-text)' }}>-{node.deletions}</span>
                          </span>
                        )}
                        <span
                          style={{ color: 'var(--mx-text-tertiary)' }}
                          title={`发帖 ${node.sentCount} 次 · 被点名/接收 ${node.receivedCount} 次`}
                        >
                          ↑{node.sentCount} ↓{node.receivedCount}
                        </span>
                      </div>
                    </div>
                  </div>
                );
              })}

              {/* Layer 3: Midpoint Edge Pills (#lastSeq · count次) */}
              {visiblePills.map(({ re, x, y, isEmphasized }) => {
                const isDimmed =
                  highlightState.hasFocus && !highlightState.activeEdgeIds.has(re.edge.id);
                return (
                  <button
                    key={`pill-${re.edge.id}`}
                    type="button"
                    onMouseEnter={() => {
                      setHoveredNodeName(null);
                      setHoveredEdgeId(re.edge.id);
                    }}
                    onMouseLeave={() =>
                      setHoveredEdgeId((prev) => (prev === re.edge.id ? null : prev))
                    }
                    onClick={() => handleToggleEdge(re.edge)}
                    className="px-1.5 py-[1px] rounded-[3px] border mx-mono text-[9.5px] font-medium whitespace-nowrap cursor-pointer transition-opacity"
                    style={{
                      position: 'absolute',
                      left: x,
                      top: y,
                      transform: 'translate(-50%, -50%)',
                      zIndex: isEmphasized ? 30 : 20,
                      backgroundColor: 'var(--mx-surface)',
                      borderColor: re.tone.border,
                      color: re.tone.color,
                      boxShadow: isEmphasized ? 'var(--mx-raised-shadow)' : 'var(--mx-card-shadow)',
                      opacity: isDimmed ? 0.2 : 1,
                    }}
                    title={`@${re.edge.from} → @${re.edge.to} · 点击按此双向对话筛选黑板`}
                  >
                    {re.isStandby
                      ? '待命'
                      : `#${re.edge.lastSeq} · ${re.edge.count}次`}
                  </button>
                );
              })}
            </div>
          </div>

          {/* Bottom Live Status Bar */}
          <div
            className="px-3 py-1.5 border-t flex flex-wrap items-center justify-between gap-2 mx-mono text-[11px]"
            style={{
              backgroundColor: 'var(--mx-surface-inset)',
              borderColor: 'var(--mx-border-subtle)',
              color: 'var(--mx-text-secondary)',
            }}
          >
            {statusInspectEdge ? (
              <>
                <div className="flex items-center gap-1 min-w-0 flex-1 overflow-hidden">
                  <span
                    className="font-semibold shrink-0"
                    style={{ color: 'var(--mx-text-primary)' }}
                  >
                    @{statusInspectEdge.from}
                  </span>
                  <span
                    className="shrink-0"
                    style={{ color: verdictToneStyle(statusInspectEdge.lastVerdict).color }}
                  >
                    {statusInspectEdge.count > 0
                      ? `──[#${statusInspectEdge.lastSeq} · ${statusInspectEdge.lastVerdictLabel} · 共 ${statusInspectEdge.count} 次]──▶`
                      : `──[${statusInspectEdge.lastVerdictLabel}]──▶`}
                  </span>
                  <span
                    className="font-semibold shrink-0"
                    style={{ color: 'var(--mx-text-primary)' }}
                  >
                    @{statusInspectEdge.to}
                  </span>
                  <span
                    className="truncate"
                    style={{ color: 'var(--mx-text-secondary)' }}
                    title={statusInspectEdge.lastHeadline}
                  >
                    ：{statusInspectEdge.lastHeadline}
                  </span>
                </div>
                {statusInspectEdge.lastSeq > 0 && (
                  <button
                    type="button"
                    onClick={() => onJumpSeq(statusInspectEdge.lastSeq)}
                    className="px-1.5 py-[1px] rounded-[3px] border text-[10px] shrink-0 hover:opacity-90"
                    style={{
                      backgroundColor: 'var(--mx-surface)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-accent-text)',
                    }}
                  >
                    跳至 #{statusInspectEdge.lastSeq}
                  </button>
                )}
              </>
            ) : activeHoveredNode ? (
              <>
                <div className="flex flex-wrap items-center gap-2 min-w-0 flex-1">
                  <span className="font-semibold" style={{ color: 'var(--mx-text-primary)' }}>
                    @{activeHoveredNode.name}
                  </span>
                  <span style={{ color: 'var(--mx-text-tertiary)' }}>
                    {activeHoveredNode.role} · {activeHoveredNode.nodeId} ·{' '}
                    {activeHoveredNode.modelShort}
                  </span>
                  <span style={{ color: 'var(--mx-accent-text)' }}>
                    {activeHoveredNode.displayStatusLabel}
                  </span>
                  <span>
                    发 {activeHoveredNode.sentCount} / 收 {activeHoveredNode.receivedCount}
                  </span>
                  {activeHoveredNode.hasDiff && (
                    <span>
                      Diff:{' '}
                      <span style={{ color: 'var(--mx-ok-text)' }}>
                        +{activeHoveredNode.insertions}
                      </span>
                      /
                      <span style={{ color: 'var(--mx-crit-text)' }}>
                        -{activeHoveredNode.deletions}
                      </span>{' '}
                      ({activeHoveredNode.filesCount} 文件)
                    </span>
                  )}
                  {activeHoveredNode.historicalNote && graph.isCompletedSwarm && (
                    <span style={{ color: 'var(--mx-text-tertiary)' }}>
                      ({activeHoveredNode.historicalNote})
                    </span>
                  )}
                </div>
                {activeHoveredNode.lastPostSeq != null && (
                  <button
                    type="button"
                    onClick={() => onJumpSeq(activeHoveredNode.lastPostSeq!)}
                    className="px-1.5 py-[1px] rounded-[3px] border text-[10px] shrink-0 hover:opacity-90"
                    style={{
                      backgroundColor: 'var(--mx-surface)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-accent-text)',
                    }}
                  >
                    最新发言 #{activeHoveredNode.lastPostSeq}
                  </button>
                )}
              </>
            ) : (
              <>
                <div className="flex items-center gap-1.5 min-w-0 flex-1 overflow-hidden">
                  <Radio
                    size={11}
                    className="shrink-0"
                    style={{
                      color: graph.isCompletedSwarm ? 'var(--mx-ok-text)' : 'var(--mx-text-tertiary)',
                    }}
                  />
                  <span
                    className="truncate"
                    style={{ color: 'var(--mx-text-secondary)' }}
                    title={graph.baton.headline}
                  >
                    {graph.baton.headline}
                  </span>
                </div>
                <span
                  className="text-[10px] shrink-0 hidden md:inline"
                  style={{ color: 'var(--mx-text-tertiary)' }}
                >
                  点击节点按成员筛选 · 点击连线按双向对话筛选 · 右上图标检视 Diff
                </span>
              </>
            )}
          </div>
        </>
      ) : (
        /* Collapsed Single-Row Compact Strip (Horizontal Scroll, Zero Multi-Line Wrap Noise) */
        <div
          className="px-3 py-2 overflow-x-auto"
          style={{ backgroundColor: 'var(--mx-bg-canvas)' }}
        >
          <div className="flex flex-nowrap items-center gap-2 whitespace-nowrap min-w-max">
            {([0, 1, 2] as SwarmTopologyTier[]).map((tierIdx, idx) => {
              const tierNodes = graph.tiers[tierIdx];
              if (tierNodes.length === 0) return null;
              const prevHasNodes =
                idx > 0 &&
                ([0, 1, 2] as SwarmTopologyTier[])
                  .slice(0, idx)
                  .some((prevT) => graph.tiers[prevT].length > 0);

              return (
                <React.Fragment key={tierIdx}>
                  {prevHasNodes && (
                    <ArrowRight
                      size={12}
                      className="shrink-0"
                      style={{ color: 'var(--mx-text-tertiary)' }}
                    />
                  )}
                  <div className="inline-flex flex-nowrap items-center gap-1.5">
                    <span
                      className="mx-mono text-[9.5px] uppercase tracking-wider shrink-0"
                      style={{ color: 'var(--mx-text-tertiary)' }}
                    >
                      {TIER_META[tierIdx].shortLabel}
                    </span>
                    {tierNodes.map((node) => {
                      const fam = familyBadgeStyle(node.modelFamily);
                      const st = nodeStatusStyle(node, graph.isCompletedSwarm);
                      const isSelected = selectedMemberLow === node.name.toLowerCase();
                      const isPairEnd = nodeInPair(node.name, pairFilter);

                      return (
                        <div
                          key={node.name}
                          className="h-6 px-2 rounded-[4px] border inline-flex items-center gap-1.5 mx-mono text-[10.5px] shrink-0 transition-colors"
                          style={{
                            backgroundColor:
                              isSelected || isPairEnd
                                ? 'var(--mx-accent-tint)'
                                : 'var(--mx-surface-raised)',
                            borderColor:
                              isSelected || isPairEnd ? 'var(--mx-accent)' : st.cardBorder,
                          }}
                        >
                          <button
                            type="button"
                            onClick={() => handleToggleNode(node.name)}
                            className="inline-flex items-center gap-1.5 hover:opacity-90"
                            title={`@${node.name} · ${node.modelShort} · ${node.nodeId} · ${node.displayStatusLabel}`}
                          >
                            <span
                              className={`w-1.5 h-1.5 rounded-full shrink-0 ${
                                st.pulseDot ? 'animate-pulse' : ''
                              }`}
                              style={{ backgroundColor: st.dotColor }}
                            />
                            <span
                              className="font-semibold"
                              style={{ color: 'var(--mx-text-primary)' }}
                            >
                              @{node.name}
                            </span>
                            <span
                              className="text-[9px] px-1 rounded-[2px] font-semibold"
                              style={{ backgroundColor: fam.bg, color: fam.color }}
                            >
                              {fam.label}
                            </span>
                            {node.hasDiff && (
                              <span className="text-[9.5px]">
                                <span style={{ color: 'var(--mx-ok-text)' }}>+{node.insertions}</span>
                                <span style={{ color: 'var(--mx-text-tertiary)' }}>/</span>
                                <span style={{ color: 'var(--mx-crit-text)' }}>-{node.deletions}</span>
                              </span>
                            )}
                          </button>

                          {(node.hasDiff || node.name !== 'coordinator') && (
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation();
                                onInspectMember(node.name);
                              }}
                              className="pl-1 border-l inline-flex items-center hover:opacity-80"
                              style={{
                                borderColor: 'var(--mx-border-subtle)',
                                color: node.hasDiff
                                  ? 'var(--mx-ok-text)'
                                  : 'var(--mx-text-tertiary)',
                              }}
                              title={`检视 @${node.name} 切片 Diff 与日志`}
                              aria-label={`检视 ${node.name} 的代码改动与日志`}
                            >
                              <FileCode size={10.5} />
                            </button>
                          )}
                        </div>
                      );
                    })}
                  </div>
                </React.Fragment>
              );
            })}

            {/* Trailing Baton Summary inside collapsed single-row strip */}
            <div
              className="pl-2 ml-1 border-l inline-flex items-center shrink-0"
              style={{ borderColor: 'var(--mx-border-subtle)' }}
            >
              {renderBatonCapsule(true)}
            </div>
          </div>
        </div>
      )}
    </section>
  );
};
