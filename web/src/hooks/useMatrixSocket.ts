import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, api, onUnauthorized } from '../api/client';
import type {
  AlertEvent,
  ClusterSummary,
  OverviewNode,
  OverviewResponse,
  SwarmEventFrame,
  WsServerFrame,
} from '../types/telemetry';

export type WsConnectionState = 'connecting' | 'connected' | 'reconnecting' | 'paused';

export interface MatrixSocketState {
  overview: OverviewResponse | null;
  loading: boolean;
  error: string | null;
  authExpired: boolean;
  wsState: WsConnectionState;
  rttMs: number | null;
  livePaused: boolean;
  lastRxNodeId: string | null;
  lastRxTimeMs: number;
  pulseSeqByNode: Record<string, number>;
  cpuDeltaFlashByNode: Record<string, number>;
  latestAlertEvent: AlertEvent | null;
  subscribeSwarmEvent: (cb: (ev: SwarmEventFrame) => void) => () => void;
  toggleLivePaused: () => void;
  refreshOverview: () => Promise<void>;
  reconnectSocket: () => void;
}

function updateClusterAndNodes(
  prev: OverviewResponse | null,
  updater: (curr: OverviewResponse) => OverviewResponse
): OverviewResponse | null {
  if (!prev) return prev;
  return updater(prev);
}

export function useMatrixSocket(enabled = true): MatrixSocketState {
  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);
  const [authExpired, setAuthExpired] = useState<boolean>(false);
  const [wsState, setWsState] = useState<WsConnectionState>('connecting');
  const [rttMs, setRttMs] = useState<number | null>(null);
  const [livePaused, setLivePaused] = useState<boolean>(false);
  const [lastRxNodeId, setLastRxNodeId] = useState<string | null>(null);
  const [lastRxTimeMs, setLastRxTimeMs] = useState<number>(() => Date.now());
  const [pulseSeqByNode, setPulseSeqByNode] = useState<Record<string, number>>({});
  const [cpuDeltaFlashByNode, setCpuDeltaFlashByNode] = useState<Record<string, number>>({});
  const [latestAlertEvent, setLatestAlertEvent] = useState<AlertEvent | null>(null);
  const [socketEpoch, setSocketEpoch] = useState<number>(0);
  const swarmListenersRef = useRef(new Set<(ev: SwarmEventFrame) => void>());

  const livePausedRef = useRef(livePaused);
  livePausedRef.current = livePaused;

  const wsRef = useRef<WebSocket | null>(null);
  const reconnectAttemptRef = useRef(0);
  const reconnectTimerRef = useRef<number | null>(null);
  const pingTimerRef = useRef<number | null>(null);
  const unmountedRef = useRef(false);

  useEffect(() => {
    return onUnauthorized(() => {
      setAuthExpired(true);
    });
  }, []);

  const refreshOverview = useCallback(async () => {
    if (!enabled) {
      setLoading(false);
      return;
    }
    try {
      const data = await api.getOverview();
      if (!unmountedRef.current) {
        setOverview(data);
        setError(null);
        setAuthExpired(false);
        setLastRxTimeMs(Date.now());
      }
    } catch (err) {
      if (!unmountedRef.current) {
        if (err instanceof ApiError && err.status === 401) {
          setAuthExpired(true);
        } else {
          setError(err instanceof Error ? err.message : '加载总览数据失败');
        }
      }
    } finally {
      if (!unmountedRef.current) {
        setLoading(false);
      }
    }
  }, [enabled]);

  useEffect(() => {
    unmountedRef.current = false;
    void refreshOverview();
    return () => {
      unmountedRef.current = true;
    };
  }, [refreshOverview]);

  const applyFrame = useCallback((frame: WsServerFrame) => {
    if (livePausedRef.current && frame.type !== 'pong') {
      return;
    }

    if (frame.type === 'pong') {
      if (typeof frame.ts === 'number') {
        const measured = Math.max(1, Date.now() - frame.ts);
        setRttMs(measured);
      }
      return;
    }

    if (frame.type === 'snapshot') {
      setOverview(frame.data);
      setError(null);
      setAuthExpired(false);
      setLastRxTimeMs(Date.now());
      return;
    }

    if (frame.type === 'metrics_tick') {
      const incomingNode: OverviewNode = frame.node;
      const incomingCluster: ClusterSummary = frame.cluster;
      setLastRxNodeId(incomingNode.id);
      setLastRxTimeMs(Date.now());
      setPulseSeqByNode((prev) => ({
        ...prev,
        [incomingNode.id]: (prev[incomingNode.id] || 0) + 1,
      }));

      setOverview((prev) =>
        updateClusterAndNodes(prev, (curr) => {
          const oldNode = curr.nodes.find((n) => n.id === incomingNode.id);
          const oldCpu = oldNode?.metrics?.cpu?.usage_pct;
          const newCpu = incomingNode.metrics?.cpu?.usage_pct;
          if (oldCpu != null && newCpu != null && Math.abs(newCpu - oldCpu) > 5) {
            setCpuDeltaFlashByNode((f) => ({
              ...f,
              [incomingNode.id]: (f[incomingNode.id] || 0) + 1,
            }));
          }

          const exists = curr.nodes.some((n) => n.id === incomingNode.id);
          const nextNodes = exists
            ? curr.nodes.map((n) => (n.id === incomingNode.id ? incomingNode : n))
            : [...curr.nodes, incomingNode];

          return {
            ...curr,
            server_time: frame.server_time ?? curr.server_time,
            cluster: incomingCluster ?? curr.cluster,
            nodes: nextNodes,
          };
        })
      );
      return;
    }

    if (frame.type === 'node_status') {
      setLastRxNodeId(frame.node_id);
      setLastRxTimeMs(Date.now());
      setPulseSeqByNode((prev) => ({
        ...prev,
        [frame.node_id]: (prev[frame.node_id] || 0) + 1,
      }));
      setOverview((prev) =>
        updateClusterAndNodes(prev, (curr) => ({
          ...curr,
          server_time: frame.server_time ?? curr.server_time,
          cluster: frame.cluster ?? curr.cluster,
          nodes: curr.nodes.map((n) =>
            n.id === frame.node_id ? { ...n, status: frame.status } : n
          ),
        }))
      );
      return;
    }

    if (frame.type === 'alert_event') {
      setLatestAlertEvent(frame.alert);
      setOverview((prev) =>
        updateClusterAndNodes(prev, (curr) => ({
          ...curr,
          cluster: frame.cluster ?? curr.cluster,
          nodes: curr.nodes.map((n) => {
            if (n.id !== frame.alert.node_id) return n;
            const currentAlerts = n.active_alerts || [];
            const filtered = currentAlerts.filter((a) => String(a.id) !== String(frame.alert.id));
            const nextAlerts =
              frame.alert.status === 'resolved' ? filtered : [frame.alert, ...filtered];
            return { ...n, active_alerts: nextAlerts };
          }),
        }))
      );
      return;
    }

    if (frame.type === 'swarm_event') {
      swarmListenersRef.current.forEach((cb) => cb(frame));
    }
  }, []);

  useEffect(() => {
    unmountedRef.current = false;

    const clearTimers = () => {
      if (reconnectTimerRef.current !== null) {
        window.clearTimeout(reconnectTimerRef.current);
        reconnectTimerRef.current = null;
      }
      if (pingTimerRef.current !== null) {
        window.clearInterval(pingTimerRef.current);
        pingTimerRef.current = null;
      }
    };

    if (!enabled) {
      clearTimers();
      if (wsRef.current) {
        wsRef.current.close();
        wsRef.current = null;
      }
      setWsState('connecting');
      return () => {
        unmountedRef.current = true;
      };
    }

    const connect = () => {
      if (unmountedRef.current) return;
      clearTimers();

      const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const wsUrl = `${proto}//${window.location.host}/api/ws`;

      setWsState(reconnectAttemptRef.current > 0 ? 'reconnecting' : 'connecting');

      let ws: WebSocket;
      try {
        ws = new WebSocket(wsUrl);
      } catch {
        scheduleReconnect();
        return;
      }
      wsRef.current = ws;

      ws.onopen = () => {
        if (unmountedRef.current) {
          ws.close();
          return;
        }
        reconnectAttemptRef.current = 0;
        setAuthExpired(false);
        setWsState(livePausedRef.current ? 'paused' : 'connected');

        const sendPing = () => {
          if (ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: 'ping', ts: Date.now() }));
          }
        };
        sendPing();
        pingTimerRef.current = window.setInterval(sendPing, 5000);
      };

      ws.onmessage = (event) => {
        try {
          const parsed = JSON.parse(event.data) as WsServerFrame;
          applyFrame(parsed);
        } catch {
          // ignore malformed frames
        }
      };

      ws.onclose = (event) => {
        clearTimers();
        if (unmountedRef.current) return;
        if (event.code === 4401 || event.code === 1008) {
          setAuthExpired(true);
        }
        setWsState('reconnecting');
        scheduleReconnect();
      };

      ws.onerror = () => {
        // onclose will handle reconnect
      };
    };

    const scheduleReconnect = () => {
      if (unmountedRef.current) return;
      const attempt = reconnectAttemptRef.current;
      reconnectAttemptRef.current = attempt + 1;
      const delayMs = Math.min(30000, 1000 * Math.pow(2, attempt));
      reconnectTimerRef.current = window.setTimeout(connect, delayMs);
    };

    reconnectAttemptRef.current = 0;
    connect();

    return () => {
      unmountedRef.current = true;
      clearTimers();
      if (wsRef.current) {
        wsRef.current.close();
        wsRef.current = null;
      }
    };
  }, [applyFrame, enabled, socketEpoch]);

  const reconnectSocket = useCallback(() => {
    setAuthExpired(false);
    setSocketEpoch((prev) => prev + 1);
  }, []);

  const subscribeSwarmEvent = useCallback((cb: (ev: SwarmEventFrame) => void) => {
    swarmListenersRef.current.add(cb);
    return () => {
      swarmListenersRef.current.delete(cb);
    };
  }, []);

  const toggleLivePaused = useCallback(() => {
    setLivePaused((prev) => {
      const next = !prev;
      setWsState((curr) => {
        if (curr === 'reconnecting' || curr === 'connecting') return curr;
        return next ? 'paused' : 'connected';
      });
      return next;
    });
  }, []);

  return {
    overview,
    loading,
    error,
    authExpired,
    wsState,
    rttMs,
    livePaused,
    lastRxNodeId,
    lastRxTimeMs,
    pulseSeqByNode,
    cpuDeltaFlashByNode,
    latestAlertEvent,
    subscribeSwarmEvent,
    toggleLivePaused,
    refreshOverview,
    reconnectSocket,
  };
}
