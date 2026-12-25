import type {
  AiQuotaOverviewResponse,
  AiQuotaRefreshResponse,
  AuthSessionResponse,
  CreateNodePayload,
  CreateNodeResponse,
  LeaseListResponse,
  LeaseOverviewResponse,
  LeaseRecord,
  MetricsWindow,
  NodeMetricsResponse,
  NodeModelCatalogItem,
  OverviewNode,
  OverviewResponse,
  RotateTokenResponse,
  SwarmChannel,
  SwarmDetailResponse,
  SwarmListResponse,
  SwarmMember,
  SwarmMergePolicy,
  SwarmMessage,
  SwarmModelRouting,
  SwarmStatus,
  SwarmSummary,
} from '../types/telemetry';

export class ApiError extends Error {
  status: number;
  code?: string;
  detail?: unknown;
  constructor(status: number, message: string, code?: string, detail?: unknown) {
    super(message);
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

type UnauthorizedListener = () => void;
const unauthorizedListeners = new Set<UnauthorizedListener>();

export function onUnauthorized(cb: UnauthorizedListener): () => void {
  unauthorizedListeners.add(cb);
  return () => unauthorizedListeners.delete(cb);
}

function notifyUnauthorized() {
  unauthorizedListeners.forEach((cb) => cb());
}

let cachedCsrfToken: string | null = null;
let inflightSessionPromise: Promise<AuthSessionResponse> | null = null;

export function getCachedCsrfToken(): string | null {
  return cachedCsrfToken;
}

export function setCachedCsrfToken(token: string | null): void {
  cachedCsrfToken = token && token.trim() ? token.trim() : null;
}

const MUTATING_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

async function fetchAuthSessionInternal(): Promise<AuthSessionResponse> {
  if (inflightSessionPromise) {
    return inflightSessionPromise;
  }
  inflightSessionPromise = (async () => {
    const res = await fetch('/api/v1/auth/session', {
      method: 'GET',
      credentials: 'include',
      headers: { Accept: 'application/json' },
    });
    if (!res.ok) {
      throw new ApiError(res.status, `HTTP ${res.status}`);
    }
    const data = (await res.json()) as AuthSessionResponse;
    if (typeof data.csrf_token === 'string' && data.csrf_token.trim()) {
      cachedCsrfToken = data.csrf_token.trim();
    }
    return data;
  })().finally(() => {
    inflightSessionPromise = null;
  });
  return inflightSessionPromise;
}

async function parseErrorResponse(res: Response): Promise<ApiError> {
  let msg = `HTTP ${res.status}`;
  let errCode: string | undefined;
  let errDetail: unknown;
  try {
    const data = await res.json();
    if (data?.detail != null) {
      errDetail = data.detail;
      if (typeof data.detail === 'string') {
        msg = data.detail;
      } else if (typeof data.detail === 'object') {
        if (typeof data.detail.code === 'string') {
          errCode = data.detail.code;
        }
        if (typeof data.detail.message === 'string') {
          msg = data.detail.message;
        } else {
          msg = JSON.stringify(data.detail);
        }
      } else {
        msg = JSON.stringify(data.detail);
      }
    } else if (data?.message) {
      msg = String(data.message);
    } else if (data?.error) {
      msg = String(data.error);
    }
  } catch {
    // ignore non-json error body
  }
  return new ApiError(res.status, msg, errCode, errDetail);
}

async function requestJson<T>(
  url: string,
  init?: RequestInit,
  options?: { suppressUnauthorizedNotify?: boolean; retriedCsrf?: boolean }
): Promise<T> {
  const method = (init?.method || 'GET').toUpperCase();
  const isMutating = MUTATING_METHODS.has(method);

  if (isMutating && !cachedCsrfToken && url !== '/api/v1/auth/session') {
    try {
      await fetchAuthSessionInternal();
    } catch {
      // proceed and let server respond with authoritative status
    }
  }

  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...((init?.headers as Record<string, string> | undefined) || {}),
  };
  if (isMutating && cachedCsrfToken && !headers['X-Matrix-CSRF']) {
    headers['X-Matrix-CSRF'] = cachedCsrfToken;
  }

  const res = await fetch(url, {
    credentials: 'include',
    ...init,
    method,
    headers,
  });

  if (res.status === 401) {
    if (!options?.suppressUnauthorizedNotify) {
      notifyUnauthorized();
    }
    const err = await parseErrorResponse(res);
    throw new ApiError(401, err.message !== 'HTTP 401' ? err.message : '会话未认证或已过期，请重新登录', err.code, err.detail);
  }

  if (!res.ok) {
    const err = await parseErrorResponse(res);
    // Automatic 1-time CSRF token refresh & retry if Hub restarted with a new app.state.csrf_token
    if (
      isMutating &&
      res.status === 403 &&
      !options?.retriedCsrf &&
      /csrf/i.test(err.message)
    ) {
      try {
        await fetchAuthSessionInternal();
        if (cachedCsrfToken) {
          return await requestJson<T>(url, init, { ...options, retriedCsrf: true });
        }
      } catch {
        // fall through and throw original error
      }
    }
    throw err;
  }

  if (res.status === 204) {
    return undefined as T;
  }
  return (await res.json()) as T;
}

export const api = {
  // 3-Tier Authentication & Session / CSRF Bootstrap
  getAuthSession(): Promise<AuthSessionResponse> {
    return fetchAuthSessionInternal();
  },

  async loginWithToken(token: string): Promise<{ ok: boolean; csrf_token?: string }> {
    const res = await requestJson<{ ok: boolean; csrf_token?: string }>(
      '/api/v1/auth/login',
      {
        method: 'POST',
        body: JSON.stringify({ token }),
      },
      { suppressUnauthorizedNotify: true }
    );
    if (typeof res?.csrf_token === 'string' && res.csrf_token.trim()) {
      cachedCsrfToken = res.csrf_token.trim();
    }
    return res;
  },

  async logout(): Promise<{ ok?: boolean }> {
    return requestJson<{ ok?: boolean }>(
      '/api/v1/auth/logout',
      {
        method: 'POST',
        body: JSON.stringify({}),
      },
      { suppressUnauthorizedNotify: true }
    );
  },

  // Cluster & Node Telemetry API
  getOverview(): Promise<OverviewResponse> {
    return requestJson<OverviewResponse>('/api/v1/overview');
  },

  getNodeMetrics(nodeId: string, window: MetricsWindow): Promise<NodeMetricsResponse> {
    return requestJson<NodeMetricsResponse>(
      `/api/v1/nodes/${encodeURIComponent(nodeId)}/metrics?window=${encodeURIComponent(window)}`
    );
  },

  async listNodes(): Promise<OverviewNode[]> {
    const res = await requestJson<OverviewNode[] | { nodes: OverviewNode[] }>('/api/v1/nodes');
    return Array.isArray(res) ? res : res.nodes ?? [];
  },

  createNode(payload: CreateNodePayload): Promise<CreateNodeResponse> {
    return requestJson<CreateNodeResponse>('/api/v1/nodes', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  async updateNode(
    nodeId: string,
    payload: Partial<
      Pick<CreateNodePayload, 'display_name' | 'role' | 'os' | 'arch' | 'sleep_alert_hours'>
    >
  ): Promise<OverviewNode> {
    const res = await requestJson<OverviewNode | { node: OverviewNode }>(
      `/api/v1/nodes/${encodeURIComponent(nodeId)}`,
      {
        method: 'PATCH',
        body: JSON.stringify(payload),
      }
    );
    return 'node' in res ? res.node : res;
  },

  rotateNodeToken(nodeId: string): Promise<RotateTokenResponse> {
    return requestJson<RotateTokenResponse>(
      `/api/v1/nodes/${encodeURIComponent(nodeId)}/rotate-token`,
      {
        method: 'POST',
      }
    );
  },

  deleteNode(nodeId: string): Promise<{ ok?: boolean }> {
    return requestJson<{ ok?: boolean }>(`/api/v1/nodes/${encodeURIComponent(nodeId)}`, {
      method: 'DELETE',
    });
  },

  // Cross-Host Resource Leases API
  getLeasesOverview(): Promise<LeaseOverviewResponse> {
    return requestJson<LeaseOverviewResponse>('/api/v1/leases/overview');
  },

  getLeases(includeInactive = false): Promise<LeaseListResponse> {
    const qs = includeInactive ? '?include_inactive=true' : '';
    return requestJson<LeaseListResponse>(`/api/v1/leases${qs}`);
  },

  releaseLease(
    leaseId: string,
    reason?: string
  ): Promise<{ ok: boolean; already_closed?: boolean; lease?: LeaseRecord }> {
    return requestJson<{ ok: boolean; already_closed?: boolean; lease?: LeaseRecord }>(
      `/api/v1/leases/${encodeURIComponent(leaseId)}/release`,
      {
        method: 'POST',
        body: JSON.stringify({
          force: true,
          reason: reason || 'web_console_force_release',
        }),
      }
    );
  },

  // Matrix Swarm Multi-Agent Orchestration API
  getSwarmModels(
    nodeId?: string
  ): Promise<{ server_time: number; models: NodeModelCatalogItem[] }> {
    const qs = nodeId ? `?node_id=${encodeURIComponent(nodeId)}` : '';
    return requestJson<{ server_time: number; models: NodeModelCatalogItem[] }>(
      `/api/v1/swarm/models${qs}`
    );
  },

  listSwarms(status: 'active' | 'all' | SwarmStatus = 'all'): Promise<SwarmListResponse> {
    return requestJson<SwarmListResponse>(
      `/api/v1/swarm?status=${encodeURIComponent(status)}`
    );
  },

  createSwarm(payload: {
    title: string;
    project: string;
    repo_root?: string;
    home_node?: string;
    merge_policy?: SwarmMergePolicy;
    model_routing?: SwarmModelRouting;
  }): Promise<SwarmDetailResponse> {
    return requestJson<SwarmDetailResponse>('/api/v1/swarm', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  getSwarmDetail(swarmId: string, includePatches = true): Promise<SwarmDetailResponse> {
    const qs = includePatches ? '?include_patches=true' : '?include_patches=false';
    return requestJson<SwarmDetailResponse>(
      `/api/v1/swarm/${encodeURIComponent(swarmId)}${qs}`
    );
  },

  getSwarmMessages(
    swarmId: string,
    params?: {
      since?: number;
      seq?: number;
      limit?: number;
      full?: boolean;
      channel?: string;
    }
  ): Promise<{
    swarm_id: string;
    head: number;
    compact_seq: number;
    omitted_count: number;
    messages: SwarmMessage[];
  }> {
    const qs = new URLSearchParams();
    if (params?.since !== undefined) qs.set('since', String(params.since));
    if (params?.seq !== undefined) qs.set('seq', String(params.seq));
    if (params?.limit !== undefined) qs.set('limit', String(params.limit));
    qs.set('full', String(params?.full ?? true));
    qs.set('channel', params?.channel ?? '*');
    return requestJson(`/api/v1/swarm/${encodeURIComponent(swarmId)}/messages?${qs.toString()}`);
  },

  updateSwarm(
    swarmId: string,
    payload: {
      title?: string;
      status?: SwarmStatus;
      merge_policy?: SwarmMergePolicy;
      model_routing?: SwarmModelRouting;
    }
  ): Promise<{ ok: boolean; swarm: SwarmSummary }> {
    return requestJson<{ ok: boolean; swarm: SwarmSummary }>(
      `/api/v1/swarm/${encodeURIComponent(swarmId)}`,
      {
        method: 'PATCH',
        body: JSON.stringify(payload),
      }
    );
  },

  swarmChannelOp(
    swarmId: string,
    payload: {
      op: 'create' | 'subscribe' | 'unsubscribe' | 'archive' | 'list';
      channel?: string;
      topic?: string;
      name?: string;
    }
  ): Promise<{ ok: boolean; channels: SwarmChannel[] }> {
    return requestJson<{ ok: boolean; channels: SwarmChannel[] }>(
      `/api/v1/swarm/${encodeURIComponent(swarmId)}/channels`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      }
    );
  },

  postSwarmMessage(
    swarmId: string,
    payload: { author?: string; channel?: string; text: string }
  ): Promise<{ ok: boolean; message: SwarmMessage }> {
    return requestJson<{ ok: boolean; message: SwarmMessage }>(
      `/api/v1/swarm/${encodeURIComponent(swarmId)}/messages`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      }
    );
  },

  addSwarmMember(
    swarmId: string,
    payload: {
      name: string;
      node_id?: string;
      role?: 'author' | 'sub-author' | 'verifier' | 'visual-verifier' | 'researcher';
      driver?: 'auto' | 'paseo' | 'cli' | 'attach';
      provider_model?: string;
      reasoning_effort?: string;
      workspace_mode?: 'inherit' | 'worktree' | 'branch';
      owned_paths?: string[];
      resources?: string[];
      channels?: string[];
      brief?: string;
      force?: boolean;
      preferred_node?: string;
    }
  ): Promise<{ ok: boolean; swarm_id: string; members: SwarmMember[]; open_board: string }> {
    return requestJson<{
      ok: boolean;
      swarm_id: string;
      members: SwarmMember[];
      open_board: string;
    }>(`/api/v1/swarm/${encodeURIComponent(swarmId)}/members`, {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  // Unified AI Subscription Quota Console API
  getAiQuotaOverview(params?: {
    home_node?: string;
    repo_root?: string;
  }): Promise<AiQuotaOverviewResponse> {
    const qs = new URLSearchParams();
    if (params?.home_node) qs.set('home_node', params.home_node);
    if (params?.repo_root) qs.set('repo_root', params.repo_root);
    const suffix = qs.toString() ? `?${qs.toString()}` : '';
    return requestJson<AiQuotaOverviewResponse>(`/api/v1/quotas/overview${suffix}`);
  },

  refreshAiQuotas(): Promise<AiQuotaRefreshResponse> {
    return requestJson<AiQuotaRefreshResponse>('/api/v1/quotas/refresh', {
      method: 'POST',
      body: JSON.stringify({}),
    });
  },

  triggerSwarmMemberAction(
    swarmId: string,
    memberName: string,
    payload: {
      action:
        | 'wake'
        | 'stop'
        | 'kill'
        | 'switch_model'
        | 'refresh_diff'
        | 'approve_merge'
        | 'clear_block';
      provider_model?: string;
      reasoning_effort?: string;
      prompt?: string;
      force?: boolean;
      reason?: string;
    }
  ): Promise<{ ok: boolean; member?: SwarmMember; message?: SwarmMessage }> {
    return requestJson<{ ok: boolean; member?: SwarmMember; message?: SwarmMessage }>(
      `/api/v1/swarm/${encodeURIComponent(swarmId)}/members/${encodeURIComponent(
        memberName
      )}/action`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      }
    );
  },

  takeoverSwarmCoordinator(
    swarmId: string,
    payload: {
      from_member?: string;
      node_id?: string;
      agent_kind?: 'antigravity' | 'claude' | 'codex' | 'human' | 'cli';
      provider_model?: string;
      force?: boolean;
      reason?: string;
    }
  ): Promise<{
    ok: boolean;
    swarm_id: string;
    coordinator_epoch: number;
    previous_epoch: number;
    coordinator?: SwarmMember;
  }> {
    return requestJson<{
      ok: boolean;
      swarm_id: string;
      coordinator_epoch: number;
      previous_epoch: number;
      coordinator?: SwarmMember;
    }>(`/api/v1/swarm/${encodeURIComponent(swarmId)}/takeover`, {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },
};
