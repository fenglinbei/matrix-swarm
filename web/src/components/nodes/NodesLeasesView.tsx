import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  Check,
  Copy,
  Cpu,
  Eye,
  EyeOff,
  HardDrive,
  KeyRound,
  Lock,
  Plus,
  RefreshCw,
  Server,
  ShieldAlert,
  Terminal,
  Trash2,
  Unlock,
} from 'lucide-react';
import { api } from '../../api/client';
import type {
  LeaseOverviewGpu,
  LeaseOverviewNode,
  LeaseOverviewResponse,
  LeaseRecord,
  NodeOs,
  NodeRole,
  OverviewNode,
} from '../../types/telemetry';
import {
  EM_DASH,
  bytesToGb,
  clampVramMb,
  formatDurationHms,
  formatGb,
  formatRelativeAge,
  getVisualStatus,
  maskTokenPrefix,
  roleLabel,
  statusShape,
  statusTextColor,
} from '../../utils/format';
import { OsIcon } from '../common/OsIcon';

const UNLEASED_BUSY_MIB = 1500;

export interface NodesLeasesViewProps {
  overviewNodes: OverviewNode[];
  onRefreshOverview: () => Promise<void>;
  onToast: (msg: string, tone?: 'info' | 'ok' | 'warn' | 'crit') => void;
  onActiveLeasesCountChange?: (count: number) => void;
}

async function copyToClipboard(text: string): Promise<boolean> {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // fallback below
    }
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

interface MergedNodeCardData {
  id: string;
  slot_code: string;
  display_name: string;
  role: NodeRole;
  os: NodeOs;
  arch: string;
  status: OverviewNode['status'];
  hostname?: string | null;
  ip?: string | null;
  last_seen_at?: number | null;
  token_prefix?: string | null;
  cpu_pct: number | null;
  mem_used_gb: number | null;
  mem_total_gb: number | null;
  gpus: LeaseOverviewGpu[];
  overviewNode?: OverviewNode;
}

function gpuAvailabilityMeta(
  gpu: LeaseOverviewGpu
): {
  code: 'FREE' | 'LEASED' | 'UNLEASED_BUSY' | 'BOOKED_EXTERNAL' | 'OFFLINE';
  badgeLabel: string;
  color: string;
  tint: string;
  barColor: string;
} {
  const raw = String(gpu.availability || '').toUpperCase();
  const inferredUnleasedBusy =
    raw !== 'LEASED' &&
    raw !== 'OFFLINE' &&
    raw !== 'BOOKED_EXTERNAL' &&
    !gpu.lease &&
    gpu.mem_used_mb >= UNLEASED_BUSY_MIB;

  if (raw === 'OFFLINE') {
    return {
      code: 'OFFLINE',
      badgeLabel: 'OFFLINE',
      color: 'var(--mx-text-tertiary)',
      tint: 'var(--mx-surface-inset)',
      barColor: 'var(--mx-offline)',
    };
  }
  if (raw === 'LEASED' || gpu.lease) {
    return {
      code: 'LEASED',
      badgeLabel: gpu.lease?.holder ? `LEASED · ${gpu.lease.holder}` : 'LEASED',
      color: 'var(--mx-accent-text)',
      tint: 'var(--mx-accent-tint)',
      barColor: 'var(--mx-accent)',
    };
  }
  if (raw === 'UNLEASED_BUSY' || inferredUnleasedBusy) {
    return {
      code: 'UNLEASED_BUSY',
      badgeLabel: `UNLEASED BUSY >= ${UNLEASED_BUSY_MIB} MiB`,
      color: 'var(--mx-warn-text)',
      tint: 'var(--mx-warn-tint)',
      barColor: 'var(--mx-warn)',
    };
  }
  if (raw === 'BOOKED_EXTERNAL') {
    return {
      code: 'BOOKED_EXTERNAL',
      badgeLabel: 'RESERVED (GUARD)',
      color: 'var(--mx-warn-text)',
      tint: 'var(--mx-warn-tint)',
      barColor: 'var(--mx-warn)',
    };
  }
  return {
    code: 'FREE',
    badgeLabel: 'FREE',
    color: 'var(--mx-ok-text)',
    tint: 'var(--mx-ok-tint)',
    barColor: 'var(--mx-ok)',
  };
}

export const NodesLeasesView: React.FC<NodesLeasesViewProps> = ({
  overviewNodes,
  onRefreshOverview,
  onToast,
  onActiveLeasesCountChange,
}) => {
  const [registryNodes, setRegistryNodes] = useState<OverviewNode[]>(overviewNodes);
  const [leaseOverview, setLeaseOverview] = useState<LeaseOverviewResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [refreshing, setRefreshing] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [releasingId, setReleasingId] = useState<string | null>(null);
  const [nowSec, setNowSec] = useState<number>(() => Math.floor(Date.now() / 1000));

  // Mesh Join Command Generator state
  const [sshHostDraft, setSshHostDraft] = useState<string>('user@gpu-host');
  const [selectedNodeForCmd, setSelectedNodeForCmd] = useState<string>('');
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  // Create Node & Token Rotation state
  const [createOpen, setCreateOpen] = useState<boolean>(false);
  const [newId, setNewId] = useState<string>('');
  const [newDisplayName, setNewDisplayName] = useState<string>('');
  const [newRole, setNewRole] = useState<NodeRole>('compute');
  const [newOs, setNewOs] = useState<NodeOs>('linux');
  const [newArch, setNewArch] = useState<string>('x86_64');
  const [submittingCreate, setSubmittingCreate] = useState<boolean>(false);

  const [mintedTokenInfo, setMintedTokenInfo] = useState<{
    nodeId: string;
    displayName: string;
    token: string;
  } | null>(null);
  const [showMintedToken, setShowMintedToken] = useState<boolean>(true);

  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [deleteConfirmInput, setDeleteConfirmInput] = useState<string>('');

  const hubOrigin =
    typeof window !== 'undefined' && window.location.origin
      ? window.location.origin
      : 'http://127.0.0.1:18770';

  const fetchAll = useCallback(
    async (silent = false) => {
      if (!silent) setLoading(true);
      try {
        const [nodesList, leasesRes] = await Promise.all([
          api.listNodes().catch(() => overviewNodes),
          api.getLeasesOverview(),
        ]);
        setRegistryNodes(nodesList);
        setLeaseOverview(leasesRes);
        setError(null);
        if (leasesRes.server_time > 0) {
          setNowSec(leasesRes.server_time);
        }
        onActiveLeasesCountChange?.(leasesRes.active_leases?.length ?? 0);
      } catch (err) {
        setError(err instanceof Error ? err.message : '加载节点与 GPU 租约态势失败');
      } finally {
        if (!silent) setLoading(false);
      }
    },
    [onActiveLeasesCountChange, overviewNodes]
  );

  useEffect(() => {
    void fetchAll(false);
    const pollId = window.setInterval(() => {
      void fetchAll(true);
    }, 15_000);
    const tickId = window.setInterval(() => {
      setNowSec((prev) => prev + 1);
    }, 1_000);
    return () => {
      window.clearInterval(pollId);
      window.clearInterval(tickId);
    };
  }, [fetchAll]);

  // Keep live metrics/status merged when WebSocket ticks overviewNodes
  useEffect(() => {
    if (!overviewNodes.length) return;
    setRegistryNodes((prev) => {
      if (!prev.length) return overviewNodes;
      const byId = new Map<string, OverviewNode>();
      for (const p of prev) byId.set(p.id, p);
      for (const live of overviewNodes) {
        const old = byId.get(live.id);
        byId.set(live.id, old ? { ...old, ...live } : live);
      }
      return Array.from(byId.values());
    });
  }, [overviewNodes]);

  const mergedNodes = useMemo<MergedNodeCardData[]>(() => {
    const leaseNodeMap = new Map<string, LeaseOverviewNode>();
    for (const ln of leaseOverview?.nodes || []) {
      leaseNodeMap.set(ln.id, ln);
    }
    const baseNodes = registryNodes.length > 0 ? registryNodes : overviewNodes;
    const seen = new Set<string>();
    const out: MergedNodeCardData[] = [];

    for (const n of baseNodes) {
      seen.add(n.id);
      const ln = leaseNodeMap.get(n.id);
      const fallbackGpus: LeaseOverviewGpu[] = (n.metrics?.gpus || []).map((g) => {
        const rkey = `gpu:${n.id}:${g.index}`;
        const matchedLease =
          (leaseOverview?.active_leases || []).find((l) => l.resource_key === rkey) || null;
        const isOnline = n.status === 'online' || n.status === 'stale';
        const availability = !isOnline
          ? 'OFFLINE'
          : matchedLease
          ? 'LEASED'
          : g.mem_used_mb >= UNLEASED_BUSY_MIB
          ? 'UNLEASED_BUSY'
          : 'FREE';
        return {
          index: g.index,
          resource_key: rkey,
          name: g.name,
          util_pct: g.util_pct,
          mem_used_mb: g.mem_used_mb,
          mem_total_mb: g.mem_total_mb,
          processes: g.processes,
          lease: matchedLease,
          availability,
        };
      });

      out.push({
        id: n.id,
        slot_code: n.slot_code || ln?.slot_code || 'N00',
        display_name: n.display_name || ln?.display_name || n.id,
        role: n.role || ln?.role || 'workstation',
        os: n.os || 'linux',
        arch: n.arch || 'x86_64',
        status: n.status || ln?.status || 'unknown',
        hostname: n.hostname || n.metrics?.host?.hostname || null,
        ip: n.ip || n.metrics?.host?.ips?.tailscale || n.metrics?.host?.ips?.lan || null,
        last_seen_at: n.last_seen_at ?? ln?.last_seen_at ?? null,
        token_prefix: n.token_prefix ?? null,
        cpu_pct: n.metrics?.cpu?.usage_pct ?? ln?.cpu_pct ?? null,
        mem_used_gb:
          bytesToGb(n.metrics?.memory?.used_bytes) ?? ln?.mem_used_gb ?? null,
        mem_total_gb:
          bytesToGb(n.metrics?.memory?.total_bytes) ?? ln?.mem_total_gb ?? null,
        gpus: ln && ln.gpus.length > 0 ? ln.gpus : fallbackGpus,
        overviewNode: n,
      });
    }

    for (const ln of leaseOverview?.nodes || []) {
      if (seen.has(ln.id)) continue;
      out.push({
        id: ln.id,
        slot_code: ln.slot_code || 'N00',
        display_name: ln.display_name || ln.id,
        role: ln.role || 'workstation',
        os: 'linux',
        arch: 'x86_64',
        status: ln.status || 'unknown',
        hostname: null,
        ip: null,
        last_seen_at: ln.last_seen_at ?? null,
        token_prefix: null,
        cpu_pct: ln.cpu_pct ?? null,
        mem_used_gb: ln.mem_used_gb ?? null,
        mem_total_gb: ln.mem_total_gb ?? null,
        gpus: ln.gpus || [],
      });
    }

    return out;
  }, [leaseOverview, overviewNodes, registryNodes]);

  const activeLeases: LeaseRecord[] = leaseOverview?.active_leases || [];

  const gpuStats = useMemo(() => {
    let total = 0;
    let free = 0;
    let leased = 0;
    let unleasedBusy = 0;
    for (const node of mergedNodes) {
      for (const g of node.gpus) {
        total += 1;
        const meta = gpuAvailabilityMeta(g);
        if (meta.code === 'FREE') free += 1;
        else if (meta.code === 'LEASED') leased += 1;
        else if (meta.code === 'UNLEASED_BUSY' || meta.code === 'BOOKED_EXTERNAL') unleasedBusy += 1;
      }
    }
    return { total, free, leased, unleasedBusy };
  }, [mergedNodes]);

  const onlineNodesCount = mergedNodes.filter(
    (n) => n.status === 'online' || n.status === 'stale'
  ).length;

  const normalizedSshTarget = useMemo(() => {
    const raw = sshHostDraft.trim() || '<host>';
    return raw.startsWith('ssh://') ? raw : `ssh://${raw}`;
  }, [sshHostDraft]);

  const joinCommand = useMemo(() => {
    const nodeFlag = selectedNodeForCmd.trim()
      ? ` --node-id ${selectedNodeForCmd.trim()}`
      : '';
    return `uvx matrix-swarm node join ${normalizedSshTarget} --hub ${hubOrigin}${nodeFlag}`;
  }, [hubOrigin, normalizedSshTarget, selectedNodeForCmd]);

  const handleCopy = async (key: string, text: string, toastMsg?: string) => {
    const ok = await copyToClipboard(text);
    if (!ok) {
      onToast('复制失败，请手动选中复制', 'warn');
      return;
    }
    setCopiedKey(key);
    if (toastMsg) onToast(toastMsg, 'ok');
    window.setTimeout(() => setCopiedKey((curr) => (curr === key ? null : curr)), 1600);
  };

  const handleManualRefresh = async () => {
    if (refreshing) return;
    setRefreshing(true);
    try {
      await Promise.all([fetchAll(true), onRefreshOverview()]);
      onToast('已刷新节点心跳与跨机 GPU 租约状态', 'ok');
    } finally {
      setRefreshing(false);
    }
  };

  const handleCreateNode = async (e: React.FormEvent) => {
    e.preventDefault();
    const idClean = newId.trim().toLowerCase();
    if (!idClean) {
      onToast('请输入节点 ID（例如 gpu-node-01）', 'warn');
      return;
    }
    setSubmittingCreate(true);
    try {
      const res = await api.createNode({
        id: idClean,
        display_name: newDisplayName.trim() || idClean,
        role: newRole,
        os: newOs,
        arch: newArch,
        sleep_alert_hours: null,
      });
      setMintedTokenInfo({
        nodeId: res.node.id,
        displayName: res.node.display_name,
        token: res.token,
      });
      setShowMintedToken(true);
      setSelectedNodeForCmd(res.node.id);
      setSshHostDraft(res.node.id);
      setCreateOpen(false);
      setNewId('');
      setNewDisplayName('');
      onToast(`已创建节点 ${res.node.display_name}（Token 仅明文展示一次）`, 'ok');
      await Promise.all([fetchAll(true), onRefreshOverview()]);
    } catch (err) {
      onToast(err instanceof Error ? err.message : '注册节点失败', 'crit');
    } finally {
      setSubmittingCreate(false);
    }
  };

  const handleRotateToken = async (node: MergedNodeCardData) => {
    try {
      const res = await api.rotateNodeToken(node.id);
      setMintedTokenInfo({
        nodeId: node.id,
        displayName: node.display_name,
        token: res.token,
      });
      setShowMintedToken(true);
      setSelectedNodeForCmd(node.id);
      onToast(`已轮换节点 ${node.display_name} Token（仅明文展示一次）`, 'ok');
      await Promise.all([fetchAll(true), onRefreshOverview()]);
    } catch (err) {
      onToast(err instanceof Error ? err.message : '轮换节点 Token 失败', 'crit');
    }
  };

  const handleConfirmDeleteNode = async () => {
    if (!confirmDeleteId) return;
    if (deleteConfirmInput.trim() !== confirmDeleteId) {
      onToast(`请输入完整节点 ID「${confirmDeleteId}」确认删除`, 'warn');
      return;
    }
    try {
      await api.deleteNode(confirmDeleteId);
      onToast(`已移除节点 ${confirmDeleteId}`, 'ok');
      if (selectedNodeForCmd === confirmDeleteId) setSelectedNodeForCmd('');
      if (mintedTokenInfo?.nodeId === confirmDeleteId) setMintedTokenInfo(null);
      setConfirmDeleteId(null);
      setDeleteConfirmInput('');
      await Promise.all([fetchAll(true), onRefreshOverview()]);
    } catch (err) {
      onToast(err instanceof Error ? err.message : '删除节点失败', 'crit');
    }
  };

  const handleReleaseLease = async (lease: LeaseRecord) => {
    setReleasingId(lease.lease_id);
    try {
      const res = await api.releaseLease(lease.lease_id, 'web_nodes_leases_release');
      onToast(
        res.already_closed
          ? `租约 ${lease.resource_key} 已处于释放态`
          : `已释放跨机锁 ${lease.resource_key} (${lease.lease_id})`,
        'ok'
      );
      await fetchAll(true);
    } catch (err) {
      onToast(err instanceof Error ? err.message : '释放租约失败', 'crit');
    } finally {
      setReleasingId(null);
    }
  };

  return (
    <div className="space-y-4">
      {/* ================= 1. Header & Action Bar ================= */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1
            className="text-[16px] font-semibold tracking-tight"
            style={{ color: 'var(--mx-text-primary)' }}
          >
            节点与跨机 GPU 租约
          </h1>
          <p className="mx-mono text-[11px] mt-0.5" style={{ color: 'var(--mx-text-tertiary)' }}>
            SSH 零配置组网 · 节点 Token 轮换 · nvidia-smi 实时显存占用防撞 (&gt;= {UNLEASED_BUSY_MIB} MiB) · matrix-lease 跨会话互斥锁
          </p>
        </div>

        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => setCreateOpen((v) => !v)}
            className="h-7 px-2.5 rounded-[4px] border mx-mono text-[11.5px] inline-flex items-center gap-1.5 transition-colors hover:border-[var(--mx-accent)]"
            style={{
              backgroundColor: createOpen ? 'var(--mx-accent-tint)' : 'var(--mx-surface)',
              borderColor: createOpen ? 'var(--mx-accent)' : 'var(--mx-border-default)',
              color: createOpen ? 'var(--mx-accent-text)' : 'var(--mx-text-primary)',
            }}
          >
            <Plus size={12} />
            <span>新建节点</span>
          </button>

          <button
            type="button"
            onClick={() => void handleManualRefresh()}
            disabled={refreshing}
            className="h-7 px-2.5 rounded-[4px] border mx-mono text-[11.5px] inline-flex items-center gap-1.5 transition-colors hover:border-[var(--mx-accent)] disabled:opacity-50"
            style={{
              backgroundColor: 'var(--mx-surface)',
              borderColor: 'var(--mx-border-default)',
              color: 'var(--mx-text-primary)',
            }}
          >
            <RefreshCw size={12} className={refreshing ? 'animate-spin' : ''} />
            <span>{refreshing ? '同步中…' : '刷新态势'}</span>
          </button>
        </div>
      </div>

      {error && (
        <div
          className="px-3 py-2 rounded-[4px] border mx-mono text-[11.5px] flex items-center justify-between gap-2"
          style={{
            backgroundColor: 'var(--mx-warn-tint)',
            borderColor: 'rgb(var(--mx-warn-rgb) / 0.35)',
            color: 'var(--mx-warn-text)',
          }}
        >
          <div className="flex items-center gap-2 min-w-0">
            <AlertTriangle size={13} className="shrink-0" />
            <span className="truncate">{error}</span>
          </div>
          <button
            type="button"
            onClick={() => void fetchAll(false)}
            className="px-2 py-0.5 rounded-[3px] border shrink-0"
            style={{ borderColor: 'rgb(var(--mx-warn-rgb) / 0.45)' }}
          >
            重试
          </button>
        </div>
      )}

      {/* ================= 2. KPI Strip ================= */}
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <div className="mx-panel p-3">
          <span className="mx-corners" />
          <div className="flex items-center justify-between">
            <span className="mx-micro">REGISTERED NODES</span>
            <Server size={13} style={{ color: 'var(--mx-accent-text)' }} />
          </div>
          <div className="mt-1 mx-mono text-[20px] font-medium leading-tight">
            <span style={{ color: onlineNodesCount > 0 ? 'var(--mx-ok-text)' : 'var(--mx-text-primary)' }}>
              {onlineNodesCount}
            </span>
            <span className="text-[12px] ml-1" style={{ color: 'var(--mx-text-tertiary)' }}>
              / {mergedNodes.length} 在线
            </span>
          </div>
          <div className="mx-mono text-[10.5px] mt-0.5" style={{ color: 'var(--mx-text-tertiary)' }}>
            无需预置种子 · 动态自动注册
          </div>
        </div>

        <div className="mx-panel p-3">
          <span className="mx-corners" />
          <div className="flex items-center justify-between">
            <span className="mx-micro">GPU POOL AVAILABILITY</span>
            <Cpu size={13} style={{ color: 'var(--mx-ok-text)' }} />
          </div>
          <div className="mt-1 mx-mono text-[20px] font-medium leading-tight">
            <span style={{ color: gpuStats.free > 0 ? 'var(--mx-ok-text)' : 'var(--mx-text-primary)' }}>
              {gpuStats.free}
            </span>
            <span className="text-[12px] ml-1" style={{ color: 'var(--mx-text-tertiary)' }}>
              / {gpuStats.total} FREE
            </span>
          </div>
          <div className="mx-mono text-[10.5px] mt-0.5" style={{ color: 'var(--mx-text-tertiary)' }}>
            租约占用 {gpuStats.leased} · 非租约占卡 {gpuStats.unleasedBusy}
          </div>
        </div>

        <div className="mx-panel p-3">
          <span className="mx-corners" />
          <div className="flex items-center justify-between">
            <span className="mx-micro">ACTIVE MATRIX-LEASES</span>
            <Lock size={13} style={{ color: activeLeases.length > 0 ? 'var(--mx-accent-text)' : 'var(--mx-text-secondary)' }} />
          </div>
          <div
            className="mt-1 mx-mono text-[20px] font-medium leading-tight"
            style={{ color: activeLeases.length > 0 ? 'var(--mx-accent-text)' : 'var(--mx-text-primary)' }}
          >
            {activeLeases.length}
          </div>
          <div className="mx-mono text-[10.5px] mt-0.5" style={{ color: 'var(--mx-text-tertiary)' }}>
            TTL 到期或 Swarm 退役自动释放
          </div>
        </div>

        <div className="mx-panel p-3">
          <span className="mx-corners" />
          <div className="flex items-center justify-between">
            <span className="mx-micro">UNLEASED VRAM GUARD</span>
            <ShieldAlert
              size={13}
              style={{
                color: gpuStats.unleasedBusy > 0 ? 'var(--mx-warn-text)' : 'var(--mx-text-secondary)',
              }}
            />
          </div>
          <div
            className="mt-1 mx-mono text-[18px] font-medium leading-tight"
            style={{
              color: gpuStats.unleasedBusy > 0 ? 'var(--mx-warn-text)' : 'var(--mx-text-primary)',
            }}
          >
            &gt;= {UNLEASED_BUSY_MIB} MiB
          </div>
          <div className="mx-mono text-[10.5px] mt-0.5" style={{ color: 'var(--mx-text-tertiary)' }}>
            自动拦截未走锁高显存训练进程防撞
          </div>
        </div>
      </div>

      {/* ================= 3. SSH Mesh Command & Create/Rotate Token Panel ================= */}
      <div className="mx-panel p-4 space-y-3">
        <span className="mx-corners" />
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Terminal size={13.5} style={{ color: 'var(--mx-accent-text)' }} />
            <span className="text-[13px] font-semibold" style={{ color: 'var(--mx-text-primary)' }}>
              跨机 SSH 一键组网 (node join)
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-2 mx-mono text-[11px]">
            <label className="flex items-center gap-1.5" style={{ color: 'var(--mx-text-tertiary)' }}>
              <span>SSH Host:</span>
              <input
                type="text"
                value={sshHostDraft}
                onChange={(e) => setSshHostDraft(e.target.value)}
                placeholder="user@gpu-host"
                aria-label="SSH 目标主机"
                className="h-7 w-40 px-2 rounded-[3px] border focus:outline-none"
                style={{
                  backgroundColor: 'var(--mx-surface-inset)',
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-primary)',
                }}
              />
            </label>
            <label className="flex items-center gap-1.5" style={{ color: 'var(--mx-text-tertiary)' }}>
              <span>Node ID:</span>
              <input
                type="text"
                value={selectedNodeForCmd}
                onChange={(e) => setSelectedNodeForCmd(e.target.value)}
                placeholder="可选 (默认远端主机名)"
                aria-label="节点 ID（可选）"
                className="h-7 w-36 px-2 rounded-[3px] border focus:outline-none"
                style={{
                  backgroundColor: 'var(--mx-surface-inset)',
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-primary)',
                }}
              />
            </label>
          </div>
        </div>

        <div className="mx-terminal-box overflow-hidden">
          <div
            className="h-7 px-3 border-b flex items-center justify-between"
            style={{ borderColor: 'var(--mx-terminal-border)' }}
          >
            <span className="mx-micro" style={{ color: 'var(--mx-terminal-muted)' }}>
              MESH ONBOARDING · 自动签发节点 Token 并拉起远端 matrix-swarmd
            </span>
            <button
              type="button"
              onClick={() => void handleCopy('mesh-join', joinCommand, '已复制跨机组网命令')}
              className="mx-mono text-[10.5px] inline-flex items-center gap-1 px-2 py-0.5 rounded-[3px] border transition-colors"
              style={{
                borderColor:
                  copiedKey === 'mesh-join'
                    ? 'rgba(61, 214, 140, 0.45)'
                    : 'rgba(255,255,255,0.14)',
                color: copiedKey === 'mesh-join' ? '#3DD68C' : '#E8ECF1',
                backgroundColor: 'rgba(255,255,255,0.04)',
              }}
            >
              {copiedKey === 'mesh-join' ? <Check size={11} /> : <Copy size={11} />}
              <span>{copiedKey === 'mesh-join' ? '已复制 ✓' : '复制命令'}</span>
            </button>
          </div>
          <pre
            className="p-3 mx-mono text-[12px] leading-[19px] overflow-x-auto m-0"
            style={{ color: 'var(--mx-terminal-text)' }}
          >
            <span style={{ color: '#2DD4E6' }}>$</span> {joinCommand}
          </pre>
        </div>

        {/* Create New Node Form */}
        {createOpen && (
          <form
            onSubmit={(e) => void handleCreateNode(e)}
            className="p-3 rounded-[5px] border grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-6 gap-2 items-end"
            style={{
              backgroundColor: 'var(--mx-surface-inset)',
              borderColor: 'rgb(var(--mx-accent-rgb) / 0.35)',
            }}
          >
            <div>
              <label className="mx-micro block mb-1">节点 ID</label>
              <input
                type="text"
                required
                placeholder="gpu-node-01"
                value={newId}
                onChange={(e) => setNewId(e.target.value)}
                className="w-full h-7 px-2 rounded-[3px] border mx-mono text-[11.5px]"
                style={{
                  backgroundColor: 'var(--mx-surface)',
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-primary)',
                }}
              />
            </div>
            <div>
              <label className="mx-micro block mb-1">显示名称</label>
              <input
                type="text"
                placeholder="4xA100 节点"
                value={newDisplayName}
                onChange={(e) => setNewDisplayName(e.target.value)}
                className="w-full h-7 px-2 rounded-[3px] border mx-mono text-[11.5px]"
                style={{
                  backgroundColor: 'var(--mx-surface)',
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-primary)',
                }}
              />
            </div>
            <div>
              <label className="mx-micro block mb-1">角色</label>
              <select
                value={newRole}
                onChange={(e) => setNewRole(e.target.value as NodeRole)}
                className="w-full h-7 px-2 rounded-[3px] border mx-mono text-[11.5px]"
                style={{
                  backgroundColor: 'var(--mx-surface)',
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-primary)',
                }}
              >
                <option value="compute">算力 (compute)</option>
                <option value="workstation">工作站 (workstation)</option>
                <option value="cloud">云节点 (cloud)</option>
              </select>
            </div>
            <div>
              <label className="mx-micro block mb-1">系统 (OS)</label>
              <select
                value={newOs}
                onChange={(e) => setNewOs(e.target.value as NodeOs)}
                className="w-full h-7 px-2 rounded-[3px] border mx-mono text-[11.5px]"
                style={{
                  backgroundColor: 'var(--mx-surface)',
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-primary)',
                }}
              >
                <option value="linux">Linux</option>
                <option value="macos">macOS</option>
                <option value="windows">Windows</option>
              </select>
            </div>
            <div>
              <label className="mx-micro block mb-1">架构 (ARCH)</label>
              <select
                value={newArch}
                onChange={(e) => setNewArch(e.target.value)}
                className="w-full h-7 px-2 rounded-[3px] border mx-mono text-[11.5px]"
                style={{
                  backgroundColor: 'var(--mx-surface)',
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-primary)',
                }}
              >
                <option value="x86_64">x86_64</option>
                <option value="arm64">arm64</option>
                <option value="aarch64">aarch64</option>
              </select>
            </div>
            <button
              type="submit"
              disabled={submittingCreate}
              className="h-7 px-3 rounded-[3px] mx-mono text-[11.5px] font-medium"
              style={{
                backgroundColor: 'var(--mx-accent-solid)',
                color: 'var(--mx-on-accent)',
              }}
            >
              {submittingCreate ? '签发中…' : '创建并签发 Token'}
            </button>
          </form>
        )}

        {/* One-time Minted / Rotated Plaintext Token Reveal Banner */}
        {mintedTokenInfo && (
          <div
            className="p-3 rounded-[5px] border space-y-2"
            style={{
              backgroundColor: 'var(--mx-ok-tint)',
              borderColor: 'rgb(var(--mx-ok-rgb) / 0.4)',
            }}
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1.5 mx-mono text-[11.5px] font-semibold" style={{ color: 'var(--mx-ok-text)' }}>
                <KeyRound size={13} />
                <span>
                  节点 {mintedTokenInfo.displayName} ({mintedTokenInfo.nodeId}) 新签发 Token（仅此一次明文展示）
                </span>
              </div>
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => setShowMintedToken((v) => !v)}
                  className="h-6 px-2 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1"
                  style={{
                    backgroundColor: 'var(--mx-surface)',
                    borderColor: 'var(--mx-border-default)',
                    color: 'var(--mx-text-secondary)',
                  }}
                >
                  {showMintedToken ? <EyeOff size={11} /> : <Eye size={11} />}
                  <span>{showMintedToken ? '掩码' : '显示'}</span>
                </button>
                <button
                  type="button"
                  onClick={() =>
                    void handleCopy('minted-tok', mintedTokenInfo.token, '已复制节点明文 Token')
                  }
                  className="h-6 px-2 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1"
                  style={{
                    backgroundColor: 'var(--mx-surface)',
                    borderColor: 'var(--mx-border-default)',
                    color: 'var(--mx-text-primary)',
                  }}
                >
                  {copiedKey === 'minted-tok' ? <Check size={11} /> : <Copy size={11} />}
                  <span>复制 Token</span>
                </button>
                <button
                  type="button"
                  onClick={() =>
                    void handleCopy(
                      'minted-daemon',
                      `MATRIX_HUB_URL="${hubOrigin}" MATRIX_NODE_ID="${mintedTokenInfo.nodeId}" MATRIX_NODE_TOKEN="${mintedTokenInfo.token}" uvx --from matrix-swarm matrix-swarmd`,
                      '已复制 matrix-swarmd 启动命令'
                    )
                  }
                  className="h-6 px-2 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1"
                  style={{
                    backgroundColor: 'var(--mx-surface)',
                    borderColor: 'var(--mx-border-default)',
                    color: 'var(--mx-accent-text)',
                  }}
                >
                  {copiedKey === 'minted-daemon' ? <Check size={11} /> : <Terminal size={11} />}
                  <span>复制守护进程命令</span>
                </button>
              </div>
            </div>
            <div
              className="px-2.5 py-1.5 rounded-[3px] border mx-mono text-[12px] break-all"
              style={{
                backgroundColor: 'var(--mx-surface)',
                borderColor: 'var(--mx-border-subtle)',
                color: 'var(--mx-text-primary)',
              }}
            >
              {showMintedToken
                ? mintedTokenInfo.token
                : `${mintedTokenInfo.token.slice(0, 7)}••••••••••••••••••••••••${mintedTokenInfo.token.slice(-4)}`}
            </div>
          </div>
        )}
      </div>

      {/* ================= 4. Registered Nodes & Per-GPU Live VRAM Bars ================= */}
      <section className="space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-1.5">
            <Server size={13} style={{ color: 'var(--mx-text-secondary)' }} />
            <h2 className="text-[13px] font-semibold" style={{ color: 'var(--mx-text-primary)' }}>
              在线 / 注册节点与 GPU 实时显存条
            </h2>
          </div>
          <div className="flex flex-wrap items-center gap-3 mx-mono text-[10.5px]" style={{ color: 'var(--mx-text-tertiary)' }}>
            <span className="inline-flex items-center gap-1">
              <span className="w-2 h-2 rounded-[1px]" style={{ backgroundColor: 'var(--mx-ok)' }} />
              FREE
            </span>
            <span className="inline-flex items-center gap-1">
              <span className="w-2 h-2 rounded-[1px]" style={{ backgroundColor: 'var(--mx-accent)' }} />
              LEASED
            </span>
            <span className="inline-flex items-center gap-1">
              <span className="w-2 h-2 rounded-[1px]" style={{ backgroundColor: 'var(--mx-warn)' }} />
              UNLEASED BUSY (&gt;= {UNLEASED_BUSY_MIB} MiB)
            </span>
          </div>
        </div>

        {confirmDeleteId && (
          <div
            className="p-3 rounded-[4px] border flex flex-wrap items-center justify-between gap-2"
            style={{
              backgroundColor: 'var(--mx-crit-tint)',
              borderColor: 'rgb(var(--mx-crit-rgb) / 0.35)',
            }}
          >
            <span className="mx-mono text-[11.5px]" style={{ color: 'var(--mx-crit-text)' }}>
              确认删除节点：请输入 <strong className="underline">{confirmDeleteId}</strong>
            </span>
            <div className="flex items-center gap-1.5">
              <input
                type="text"
                placeholder={confirmDeleteId}
                value={deleteConfirmInput}
                onChange={(e) => setDeleteConfirmInput(e.target.value)}
                className="h-7 w-32 px-2 rounded-[3px] border mx-mono text-[11px] focus:outline-none"
                style={{
                  backgroundColor: 'var(--mx-surface)',
                  borderColor: 'var(--mx-crit)',
                  color: 'var(--mx-text-primary)',
                }}
              />
              <button
                type="button"
                onClick={() => void handleConfirmDeleteNode()}
                className="h-7 px-2.5 rounded-[3px] mx-mono text-[11px]"
                style={{
                  backgroundColor: 'var(--mx-crit-solid)',
                  color: 'var(--mx-on-crit)',
                }}
              >
                确认删除
              </button>
              <button
                type="button"
                onClick={() => setConfirmDeleteId(null)}
                className="h-7 px-2.5 rounded-[3px] border mx-mono text-[11px]"
                style={{
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-secondary)',
                }}
              >
                取消
              </button>
            </div>
          </div>
        )}

        {loading && !mergedNodes.length ? (
          <div
            className="mx-panel p-8 text-center mx-mono text-[12px]"
            style={{ color: 'var(--mx-text-tertiary)' }}
          >
            <span className="mx-corners" />
            正在加载节点列表与 GPU 显存遥测…
          </div>
        ) : mergedNodes.length === 0 ? (
          <div
            className="mx-panel p-6 text-center space-y-2 mx-mono text-[12px]"
            style={{ color: 'var(--mx-text-tertiary)' }}
          >
            <span className="mx-corners" />
            <div>当前尚无注册节点</div>
            <div className="text-[11px]">
              运行 <code style={{ color: 'var(--mx-accent-text)' }}>uvx matrix-swarm up</code> 自动引导本机节点，或使用上方{' '}
              <code style={{ color: 'var(--mx-accent-text)' }}>uvx matrix-swarm node join</code> 接入远端主机。
            </div>
          </div>
        ) : (
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
            {mergedNodes.map((node) => {
              const vs = node.overviewNode
                ? getVisualStatus(node.overviewNode)
                : node.status === 'online'
                ? 'ok'
                : node.status === 'stale'
                ? 'warn'
                : node.status === 'sleeping'
                ? 'sleep'
                : node.status === 'offline'
                ? 'offline'
                : 'unknown';
              const sCol = statusTextColor(vs);
              const sshHostForNode = node.ip || node.hostname || node.id;
              const nodeJoinSnippet = `uvx matrix-swarm node join ssh://${sshHostForNode} --hub ${hubOrigin} --node-id ${node.id}`;

              return (
                <div key={node.id} className="mx-panel p-3.5 flex flex-col gap-3 min-w-0">
                  <span className="mx-corners" />

                  {/* Node Header */}
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="flex items-center gap-1.5 flex-wrap">
                        <span className="mx-mono text-[12px]" style={{ color: sCol }}>
                          {statusShape(vs)}
                        </span>
                        <span
                          className="mx-mono text-[11px]"
                          style={{ color: 'var(--mx-text-tertiary)' }}
                        >
                          {node.slot_code}
                        </span>
                        <span
                          className="text-[13.5px] font-semibold truncate"
                          style={{ color: 'var(--mx-text-primary)' }}
                        >
                          {node.display_name}
                        </span>
                        {node.display_name !== node.id && (
                          <span
                            className="mx-mono text-[11px]"
                            style={{ color: 'var(--mx-text-tertiary)' }}
                          >
                            ({node.id})
                          </span>
                        )}
                        <span
                          className="mx-mono text-[10px] px-1.5 py-[1px] rounded-[2px] uppercase"
                          style={{
                            backgroundColor: 'var(--mx-surface-inset)',
                            color: sCol,
                          }}
                        >
                          {node.status}
                        </span>
                      </div>

                      <div
                        className="mt-1 flex flex-wrap items-center gap-x-2.5 gap-y-1 mx-mono text-[11px]"
                        style={{ color: 'var(--mx-text-secondary)' }}
                      >
                        <span className="inline-flex items-center gap-1">
                          <OsIcon os={node.os} size={12} />
                          <span>
                            {node.os}/{node.arch}
                          </span>
                        </span>
                        <span>· {roleLabel(node.role)}</span>
                        <span>· Token {maskTokenPrefix(node.token_prefix)}</span>
                        <span style={{ color: 'var(--mx-text-tertiary)' }}>
                          · 心跳{' '}
                          {node.last_seen_at
                            ? `${formatRelativeAge(node.last_seen_at, nowSec)} 前`
                            : '未上报'}
                        </span>
                      </div>
                    </div>

                    {/* Node Quick Actions */}
                    <div className="flex items-center gap-1 shrink-0">
                      <button
                        type="button"
                        onClick={() => {
                          setSshHostDraft(sshHostForNode);
                          setSelectedNodeForCmd(node.id);
                          void handleCopy(
                            `join-${node.id}`,
                            nodeJoinSnippet,
                            `已复制节点 ${node.id} 的 SSH 组网命令`
                          );
                        }}
                        title={nodeJoinSnippet}
                        className="h-6 px-2 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1 transition-colors hover:border-[var(--mx-accent)]"
                        style={{
                          backgroundColor: 'var(--mx-surface)',
                          borderColor: 'var(--mx-border-default)',
                          color: 'var(--mx-accent-text)',
                        }}
                      >
                        {copiedKey === `join-${node.id}` ? (
                          <Check size={10.5} />
                        ) : (
                          <Copy size={10.5} />
                        )}
                        <span>组网命令</span>
                      </button>

                      <button
                        type="button"
                        onClick={() => void handleRotateToken(node)}
                        title="轮换该节点的鉴权 Token"
                        className="h-6 px-2 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1 transition-colors hover:border-[var(--mx-accent)]"
                        style={{
                          backgroundColor: 'var(--mx-surface)',
                          borderColor: 'var(--mx-border-default)',
                          color: 'var(--mx-text-secondary)',
                        }}
                      >
                        <KeyRound size={10.5} />
                        <span>轮换 Token</span>
                      </button>

                      <button
                        type="button"
                        onClick={() => {
                          setConfirmDeleteId(node.id);
                          setDeleteConfirmInput('');
                        }}
                        title="移除节点"
                        aria-label={`删除节点 ${node.id}`}
                        className="h-6 w-6 rounded-[3px] border inline-flex items-center justify-center transition-colors hover:border-[var(--mx-crit)] hover:text-[var(--mx-crit-text)]"
                        style={{
                          backgroundColor: 'var(--mx-surface)',
                          borderColor: 'var(--mx-border-default)',
                          color: 'var(--mx-text-tertiary)',
                        }}
                      >
                        <Trash2 size={11} />
                      </button>
                    </div>
                  </div>

                  {/* CPU / RAM Summary Strip */}
                  <div
                    className="px-2.5 py-1.5 rounded-[4px] border flex flex-wrap items-center justify-between gap-2 mx-mono text-[11px]"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-subtle)',
                      color: 'var(--mx-text-secondary)',
                    }}
                  >
                    <span>
                      CPU:{' '}
                      <strong style={{ color: 'var(--mx-text-primary)' }}>
                        {node.cpu_pct != null ? `${node.cpu_pct.toFixed(1)}%` : EM_DASH}
                      </strong>
                    </span>
                    <span>
                      RAM:{' '}
                      <strong style={{ color: 'var(--mx-text-primary)' }}>
                        {node.mem_used_gb != null && node.mem_total_gb != null
                          ? `${formatGb(node.mem_used_gb, node.mem_total_gb)} / ${formatGb(
                              node.mem_total_gb,
                              node.mem_total_gb
                            )} GiB`
                          : EM_DASH}
                      </strong>
                    </span>
                    {node.ip && (
                      <span style={{ color: 'var(--mx-text-tertiary)' }}>IP: {node.ip}</span>
                    )}
                  </div>

                  {/* Per-GPU Live VRAM Bars */}
                  {node.gpus.length > 0 ? (
                    <div className="space-y-2">
                      {node.gpus.map((gpu) => {
                        const meta = gpuAvailabilityMeta(gpu);
                        const totalMb = gpu.mem_total_mb > 0 ? gpu.mem_total_mb : 0;
                        const usedMb = clampVramMb(gpu.mem_used_mb, totalMb);
                        const usedPct =
                          totalMb > 0 ? Math.min(100, (usedMb / totalMb) * 100) : 0;
                        const guardTickPct =
                          totalMb > UNLEASED_BUSY_MIB
                            ? (UNLEASED_BUSY_MIB / totalMb) * 100
                            : null;

                        return (
                          <div
                            key={gpu.resource_key}
                            className="p-2.5 rounded-[4px] border space-y-1.5"
                            style={{
                              backgroundColor: 'var(--mx-surface-inset)',
                              borderColor:
                                meta.code === 'UNLEASED_BUSY'
                                  ? 'rgb(var(--mx-warn-rgb) / 0.38)'
                                  : meta.code === 'LEASED'
                                  ? 'rgb(var(--mx-accent-rgb) / 0.32)'
                                  : 'var(--mx-border-subtle)',
                            }}
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2 mx-mono text-[11px]">
                              <div className="flex items-center gap-1.5 min-w-0">
                                <span
                                  className="px-1.5 py-[0.5px] rounded-[2px] border font-semibold shrink-0"
                                  style={{
                                    backgroundColor: 'var(--mx-surface)',
                                    borderColor: 'var(--mx-border-default)',
                                    color: 'var(--mx-text-primary)',
                                  }}
                                >
                                  {gpu.resource_key}
                                </span>
                                <span
                                  className="truncate"
                                  style={{ color: 'var(--mx-text-secondary)' }}
                                  title={gpu.name || undefined}
                                >
                                  {gpu.name || `GPU #${gpu.index}`}
                                </span>
                              </div>

                              <span
                                className="px-1.5 py-[1px] rounded-[2px] text-[10px] font-semibold shrink-0"
                                style={{
                                  backgroundColor: meta.tint,
                                  color: meta.color,
                                }}
                              >
                                {meta.badgeLabel}
                              </span>
                            </div>

                            {/* VRAM Progress Bar with 1500 MiB Guard Threshold Tick */}
                            <div className="mx-bar-track" style={{ height: '6px' }}>
                              <div
                                className="mx-bar-fill"
                                style={{
                                  width: `${usedPct.toFixed(1)}%`,
                                  backgroundColor: meta.barColor,
                                }}
                              />
                              <span className="mx-bar-tick" style={{ left: '25%' }} />
                              <span className="mx-bar-tick" style={{ left: '50%' }} />
                              <span className="mx-bar-tick" style={{ left: '75%' }} />
                              {guardTickPct != null && (
                                <span
                                  title={`非租约显存防撞阈值: ${UNLEASED_BUSY_MIB} MiB`}
                                  className="absolute top-[-1px] bottom-[-1px] w-[1.5px] z-[3]"
                                  style={{
                                    left: `${guardTickPct.toFixed(1)}%`,
                                    backgroundColor: 'rgb(var(--mx-warn-rgb) / 0.75)',
                                  }}
                                />
                              )}
                            </div>

                            <div
                              className="flex flex-wrap items-center justify-between gap-2 mx-mono text-[10.5px]"
                              style={{ color: 'var(--mx-text-tertiary)' }}
                            >
                              <span>
                                VRAM{' '}
                                <strong style={{ color: 'var(--mx-text-primary)' }}>
                                  {Math.round(usedMb)}
                                </strong>{' '}
                                / {totalMb > 0 ? `${Math.round(totalMb)} MiB` : EM_DASH} (
                                {usedPct.toFixed(0)}%)
                              </span>
                              <span>
                                UTIL{' '}
                                <strong style={{ color: 'var(--mx-text-secondary)' }}>
                                  {gpu.util_pct != null ? `${Math.round(gpu.util_pct)}%` : EM_DASH}
                                </strong>
                                {gpu.lease && (
                                  <>
                                    {' · '}
                                    <span style={{ color: 'var(--mx-accent-text)' }}>
                                      TTL {formatDurationHms(gpu.lease.remaining_sec)}
                                    </span>
                                  </>
                                )}
                              </span>
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  ) : (
                    <div
                      className="px-2.5 py-2 rounded-[4px] border border-dashed mx-mono text-[11px] flex items-center gap-1.5"
                      style={{
                        borderColor: 'var(--mx-border-subtle)',
                        color: 'var(--mx-text-tertiary)',
                      }}
                    >
                      <HardDrive size={12} />
                      <span>CPU 工作站节点（未检测到 NVIDIA GPU 显存上报）</span>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* ================= 5. Cross-Host Active matrix-lease Table ================= */}
      <section className="space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-1.5">
            <Lock size={13} style={{ color: 'var(--mx-text-secondary)' }} />
            <h2 className="text-[13px] font-semibold" style={{ color: 'var(--mx-text-primary)' }}>
              跨主机活跃 matrix-lease 租约表
            </h2>
          </div>
          <span className="mx-mono text-[11px]" style={{ color: 'var(--mx-text-tertiary)' }}>
            CLI 示例: <code style={{ color: 'var(--mx-accent-text)' }}>matrix-lease run gpu:local:0 --project demo --task &quot;eval&quot; -- python eval.py</code>
          </span>
        </div>

        <div className="mx-panel overflow-hidden">
          <span className="mx-corners" />
          {activeLeases.length === 0 ? (
            <div
              className="p-6 text-center mx-mono text-[12px]"
              style={{ color: 'var(--mx-text-tertiary)' }}
            >
              当前无活跃跨机资源租约锁（所有在线空闲 GPU 均可直接申请）
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left border-collapse">
                <thead>
                  <tr
                    className="h-8 border-b mx-micro"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                    }}
                  >
                    <th className="px-3 font-medium">RESOURCE KEY</th>
                    <th className="px-2.5 font-medium">TARGET / CALLER</th>
                    <th className="px-2.5 font-medium">HOLDER</th>
                    <th className="px-2.5 font-medium">PROJECT · TASK</th>
                    <th className="px-2.5 font-medium">TTL 剩余</th>
                    <th className="px-3 font-medium text-right">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {activeLeases.map((lease) => {
                    const liveRem = Math.max(0, lease.expires_at - nowSec);
                    const isReleasing = releasingId === lease.lease_id;
                    return (
                      <tr
                        key={lease.lease_id}
                        className="h-10 border-b text-[12px]"
                        style={{ borderColor: 'var(--mx-border-subtle)' }}
                      >
                        <td className="px-3 mx-mono font-semibold" style={{ color: 'var(--mx-accent-text)' }}>
                          {lease.resource_key}
                        </td>
                        <td className="px-2.5 mx-mono text-[11.5px]" style={{ color: 'var(--mx-text-secondary)' }}>
                          {lease.target_node}
                          {lease.caller_node && lease.caller_node !== lease.target_node
                            ? ` ← ${lease.caller_node}`
                            : ''}
                        </td>
                        <td className="px-2.5 mx-mono text-[11.5px]" style={{ color: 'var(--mx-text-primary)' }}>
                          <span>{lease.holder}</span>
                          {lease.agent_kind && (
                            <span
                              className="ml-1.5 text-[10px] px-1 py-[0.5px] rounded-[2px]"
                              style={{
                                backgroundColor: 'var(--mx-surface-inset)',
                                color: 'var(--mx-text-tertiary)',
                              }}
                            >
                              {lease.agent_kind}
                            </span>
                          )}
                        </td>
                        <td
                          className="px-2.5 text-[11.5px] max-w-[280px] truncate"
                          style={{ color: 'var(--mx-text-secondary)' }}
                          title={`${lease.project} · ${lease.task}`}
                        >
                          <span className="mx-mono" style={{ color: 'var(--mx-text-primary)' }}>
                            {lease.project || EM_DASH}
                          </span>
                          {lease.task ? ` · ${lease.task}` : ''}
                        </td>
                        <td
                          className="px-2.5 mx-mono text-[11.5px]"
                          style={{
                            color:
                              liveRem < 120
                                ? 'var(--mx-warn-text)'
                                : 'var(--mx-text-secondary)',
                          }}
                        >
                          {formatDurationHms(liveRem)}
                        </td>
                        <td className="px-3 text-right whitespace-nowrap">
                          <button
                            type="button"
                            disabled={isReleasing}
                            onClick={() => void handleReleaseLease(lease)}
                            className="h-6 px-2 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1 transition-colors hover:border-[var(--mx-crit)] hover:text-[var(--mx-crit-text)] disabled:opacity-50"
                            style={{
                              backgroundColor: 'var(--mx-surface)',
                              borderColor: 'var(--mx-border-default)',
                              color: 'var(--mx-text-secondary)',
                            }}
                          >
                            <Unlock size={10.5} />
                            <span>{isReleasing ? '释放中…' : '释放锁'}</span>
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </section>
    </div>
  );
};

export default NodesLeasesView;
