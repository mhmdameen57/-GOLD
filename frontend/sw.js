// Service worker of the installable app (PWA). Its only jobs: make the app installable, and show
// a clear offline page instead of the browser's error when the network is gone.
//
// It never caches the API or the live socket: those are personal, live data (a cache in front of
// the platform once served one user's answers to others, 2026-12-11). Pages and assets go to the
// network first, so a deploy is seen at once; the cached copy is only an offline fallback.
const VERSION = 'v1';
const CACHE = `gold-shell-${VERSION}`;
const OFFLINE_URL = '/offline.html';
const PRECACHE = [
  OFFLINE_URL,
  '/assets/css/app.css',
  '/assets/css/fonts.css',
  '/assets/css/tokens.css',
  '/assets/css/base.css',
  '/assets/css/layout.css',
  '/assets/css/utilities.css',
  '/assets/css/components/button.css',
  '/assets/css/components/card.css',
  '/assets/css/components/badge.css',
  '/assets/css/components/form.css',
  '/assets/css/components/table.css',
  '/assets/css/components/modal.css',
  '/assets/css/components/drawer.css',
  '/assets/css/components/toast.css',
  '/assets/css/components/kill-switch.css',
  '/assets/css/components/signal-card.css',
  '/assets/css/components/stat-tile.css',
  '/assets/css/components/chart.css',
  '/assets/css/components/banner.css',
  '/assets/css/components/patterns.css',
  '/assets/css/pages/offline.css',
  '/assets/fonts/ibm-plex-sans-arabic-arabic-400-normal.woff2',
  '/assets/fonts/ibm-plex-sans-arabic-arabic-700-normal.woff2',
  '/assets/icons/app-192.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches
      .open(CACHE)
      .then((cache) => cache.addAll(PRECACHE))
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

function cacheable(response) {
  if (!response.ok || response.type !== 'basic') return false;
  return !/no-store|private/i.test(response.headers.get('Cache-Control') ?? '');
}

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  // Live and personal: always straight to the network, never stored.
  if (url.pathname.startsWith('/api/') || url.pathname === '/ws') return;

  if (request.mode === 'navigate') {
    // Pages: the network; offline, the offline page (never another user's or an old page).
    event.respondWith(fetch(request).catch(() => caches.match(OFFLINE_URL)));
    return;
  }
  if (url.pathname.startsWith('/assets/') || url.pathname.startsWith('/vendor/')) {
    event.respondWith(
      fetch(request)
        .then((response) => {
          if (cacheable(response)) {
            const copy = response.clone();
            caches.open(CACHE).then((cache) => cache.put(request, copy));
          }
          return response;
        })
        .catch(() => caches.match(request).then((hit) => hit ?? Response.error())),
    );
  }
});
