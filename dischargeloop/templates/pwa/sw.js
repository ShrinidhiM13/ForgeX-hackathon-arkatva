/* DischargeLoop Conservative Service Worker (versioned static cache + clean offline fallback) */
const CACHE_NAME = 'dl-static-{{ asset_version }}';
const OFFLINE_URL = '{{ url_for("pwa.offline") }}';

const PRECACHE_URLS = [
  OFFLINE_URL,
  '{{ url_for("static", filename="css/app.min.css", v=asset_version) }}',
  '{{ url_for("static", filename="css/landing.min.css", v=asset_version) }}',
  '{{ url_for("static", filename="css/theme.css", v=asset_version) }}',
  '{{ url_for("static", filename="js/app.js", v=asset_version) }}',
  '{{ url_for("static", filename="js/pwa.js", v=asset_version) }}',
  '{{ url_for("static", filename="icons/sprite.svg", v=asset_version) }}',
  '{{ url_for("static", filename="pwa/icon-192.png") }}',
  '{{ url_for("static", filename="pwa/icon-512.png") }}'
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(PRECACHE_URLS))
  );
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys
          .filter((key) => key.startsWith('dl-') && key !== CACHE_NAME)
          .map((oldKey) => caches.delete(oldKey))
      )
    ).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const { request } = event;

  // Never intercept or cache non-GET requests (POST, PUT, PATCH, DELETE)
  if (request.method !== 'GET') {
    return;
  }

  let url;
  try {
    url = new URL(request.url);
  } catch (e) {
    return;
  }

  // Leave cross-origin requests untouched
  if (url.origin !== self.location.origin) {
    return;
  }

  const acceptHeader = request.headers.get('accept') || '';
  const isHtmlNavigation = request.mode === 'navigate' || acceptHeader.includes('text/html');

  // HTML / authenticated routes: always network-only, never cached; serve offline fallback on network failure
  if (isHtmlNavigation) {
    if (url.pathname === OFFLINE_URL) {
      event.respondWith(
        caches.match(OFFLINE_URL).then((cached) => cached || fetch(request))
      );
      return;
    }

    event.respondWith(
      fetch(request).catch(() =>
        caches.match(OFFLINE_URL).then((cached) => {
          if (cached) return cached;
          return new Response(
            '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Offline · DischargeLoop</title></head><body style="font-family:system-ui,sans-serif;padding:2rem;text-align:center;color:#0f172a;background:#f8fafc"><h1>You are offline</h1><p>Reconnect to the internet to load live DischargeLoop clinical records.</p><button onclick="location.reload()" style="padding:0.6rem 1.2rem;border-radius:8px;border:none;background:#087E83;color:#fff;cursor:pointer">Try Again</button></body></html>',
            { status: 503, headers: { 'Content-Type': 'text/html; charset=utf-8' } }
          );
        })
      )
    );
    return;
  }

  // Static versioned assets only: cache-first, storing only HTTP 200 basic responses
  if (url.pathname.startsWith('/static/')) {
    event.respondWith(
      caches.match(request).then((cached) => {
        if (cached) return cached;
        return fetch(request).then((networkResponse) => {
          if (
            networkResponse &&
            networkResponse.status === 200 &&
            networkResponse.type === 'basic'
          ) {
            const copy = networkResponse.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(request, copy)).catch(() => {});
          }
          return networkResponse;
        });
      })
    );
  }

  // All API, webhook, manifest, auth JSON/action endpoints go straight to network without interception
});
