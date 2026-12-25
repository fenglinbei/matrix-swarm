/* Matrix Swarm OAuth2-Proxy-Safe Service Worker
 *
 * Security & auth invariant:
 * - NEVER intercept or cache /api/*, /ingest/*, /oauth2/*, /healthz,
 *   /install-agent.*, /sw.js, or any `navigate` / HTML document request.
 *   Navigation always goes straight to the network so 401/302 oauth2-proxy
 *   redirects and token sessions work with zero interference.
 * - ONLY cache same-origin public static icon & manifest assets.
 */

const CACHE_PREFIX = 'matrix-pwa-static-';
const CACHE_NAME = `${CACHE_PREFIX}v1`;

const PUBLIC_STATIC_ALLOWLIST = new Set([
  '/manifest.webmanifest',
  '/favicon.svg',
  '/apple-touch-icon.png',
  '/pwa-192.png',
  '/pwa-512.png',
  '/pwa-maskable-512.png',
]);

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then(async (cache) => {
        await Promise.all(
          Array.from(PUBLIC_STATIC_ALLOWLIST).map(async (path) => {
            try {
              const res = await fetch(new Request(path, { cache: 'reload' }));
              if (res.ok && res.status === 200 && res.type === 'basic') {
                await cache.put(path, res);
              }
            } catch {
              // Non-fatal: allow SW installation to proceed even if one icon fetch transiently fails
            }
          })
        );
      })
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((key) => key.startsWith(CACHE_PREFIX) && key !== CACHE_NAME)
            .map((staleKey) => caches.delete(staleKey))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const { request } = event;

  // Never intercept non-GET or document navigations (preserves oauth2-proxy 302/401 redirects)
  if (
    request.method !== 'GET' ||
    request.mode === 'navigate' ||
    request.destination === 'document'
  ) {
    return;
  }

  let url;
  try {
    url = new URL(request.url);
  } catch {
    return;
  }

  // Strictly same-origin only
  if (url.origin !== self.location.origin) {
    return;
  }

  // Explicit auth/API/runtime denylist + strict public static allowlist
  const p = url.pathname;
  if (
    p.startsWith('/api/') ||
    p === '/api' ||
    p.startsWith('/ingest/') ||
    p === '/ingest' ||
    p.startsWith('/oauth2/') ||
    p === '/oauth2' ||
    p === '/healthz' ||
    p.startsWith('/install-agent.') ||
    p === '/sw.js' ||
    !PUBLIC_STATIC_ALLOWLIST.has(p)
  ) {
    return;
  }

  event.respondWith(
    caches.open(CACHE_NAME).then(async (cache) => {
      const cached = await cache.match(p);
      const networkPromise = fetch(request)
        .then((response) => {
          if (response && response.ok && response.status === 200 && response.type === 'basic') {
            cache.put(p, response.clone()).catch(() => {});
          }
          return response;
        })
        .catch(() => null);

      if (cached) {
        event.waitUntil(networkPromise);
        return cached;
      }
      const networkResp = await networkPromise;
      if (networkResp) {
        return networkResp;
      }
      return new Response('', { status: 504, statusText: 'Gateway Timeout' });
    })
  );
});

function resolveSafeTargetUrl(payload) {
  const origin = self.location.origin;
  const rawUrl = payload && typeof payload.targetUrl === 'string' ? payload.targetUrl.trim() : '';
  if (rawUrl) {
    try {
      const parsed = new URL(rawUrl, origin);
      if (parsed.origin === origin) {
        return parsed.href;
      }
    } catch {
      // fall through to structured builder
    }
  }

  if (payload && typeof payload === 'object') {
    if (payload.swarmId) {
      let hash = `#swarm=${encodeURIComponent(String(payload.swarmId))}`;
      if (typeof payload.seq === 'number' && Number.isFinite(payload.seq) && payload.seq > 0) {
        hash += `&seq=${Math.trunc(payload.seq)}`;
      }
      if (payload.memberName) {
        hash += `&member=${encodeURIComponent(String(payload.memberName))}`;
      }
      return `${origin}/${hash}`;
    }
    if (payload.view === 'nodes') return `${origin}/#nodes`;
    if (payload.view === 'quotas') return `${origin}/#quotas`;
    if (payload.view === 'swarm') return `${origin}/#swarm`;
  }
  return `${origin}/`;
}

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const payload =
    event.notification && event.notification.data && typeof event.notification.data === 'object'
      ? event.notification.data
      : {};
  const targetUrl = resolveSafeTargetUrl(payload);

  event.waitUntil(
    self.clients
      .matchAll({ type: 'window', includeUncontrolled: true })
      .then(async (clientList) => {
        const sameOriginClients = clientList.filter((client) => {
          try {
            return new URL(client.url).origin === self.location.origin;
          } catch {
            return false;
          }
        });

        const preferred =
          sameOriginClients.find((c) => c.focused) ||
          sameOriginClients.find((c) => c.visibilityState === 'visible') ||
          sameOriginClients[0];

        if (preferred) {
          try {
            if (typeof preferred.focus === 'function') {
              await preferred.focus();
            }
          } catch {
            // Continue posting message even if focus is restricted
          }
          preferred.postMessage({
            type: 'MX_NOTIFICATION_OPEN',
            payload,
          });
          return;
        }

        if (typeof self.clients.openWindow === 'function') {
          await self.clients.openWindow(targetUrl);
        }
      })
  );
});
