{% autoescape off %}/* МедЗапись — service worker ({{ version }})
 *
 * Стратегия:
 *  - Страницы (HTML) всегда берутся из сети: записи, очередь и личные данные
 *    должны быть актуальными и НЕ сохраняются в кэш. Без сети показывается /offline/.
 *  - Статические файлы (/static/, шрифты, иконки, Bootstrap с CDN) —
 *    из кэша с фоновым обновлением (stale-while-revalidate).
 *  - POST-запросы, API, WebSocket, админка и авторизация не перехватываются.
 */
const VERSION = '{{ version }}';
const STATIC_CACHE = 'medzapis-static-' + VERSION;
const PAGES_CACHE = 'medzapis-pages-' + VERSION;
const OFFLINE_URL = '/offline/';
const PRECACHE = {{ precache_json }};

const CDN_HOSTS = ['cdn.jsdelivr.net', 'fonts.googleapis.com', 'fonts.gstatic.com', 'cdnjs.cloudflare.com'];
const BYPASS = [/^\/admin\//, /^\/api\//, /^\/ws\//, /^\/accounts\//, /^\/i18n\//];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(PAGES_CACHE)
      .then((cache) => cache.addAll(PRECACHE))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((k) => k.startsWith('medzapis-') && !k.endsWith(VERSION)).map((k) => caches.delete(k))
      ))
      .then(() => self.clients.claim())
  );
});

function staleWhileRevalidate(request) {
  return caches.open(STATIC_CACHE).then((cache) =>
    cache.match(request).then((cached) => {
      const network = fetch(request)
        .then((response) => {
          if (response && (response.ok || response.type === 'opaque')) {
            cache.put(request, response.clone());
          }
          return response;
        })
        .catch(() => cached);
      return cached || network;
    })
  );
}

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;

  const url = new URL(request.url);
  const sameOrigin = url.origin === self.location.origin;

  if (sameOrigin && BYPASS.some((re) => re.test(url.pathname))) return;

  // Переходы между страницами: только сеть, офлайн-страница при её отсутствии
  if (request.mode === 'navigate') {
    event.respondWith(
      fetch(request).catch(() => caches.match(OFFLINE_URL))
    );
    return;
  }

  // Статика сайта и библиотеки с CDN
  if ((sameOrigin && url.pathname.startsWith('/static/')) || CDN_HOSTS.includes(url.hostname)) {
    event.respondWith(staleWhileRevalidate(request));
  }
  // Остальное (медиафайлы, JSON и т. п.) — обычным способом через сеть
});
{% endautoescape %}
