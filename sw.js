/* 경영지도사·AX 공고 레이더 — 오프라인 캐시 (로컬 서버·https 에서만 동작) */
/* 주의: 캐시 이름을 바꾸면 이전 캐시가 지워지고 새 파일을 받는다.
   data.js·index.html 은 네트워크 우선(실패 시 캐시)이라 새 수집분이 바로 반영된다. */
const CACHE = 'kmtca-radar-v2026-11-28b';
const ASSETS = ['./index.html', './data.js', './manifest.json', './icon-192.png', './icon-512.png'];

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(ASSETS)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', e => {
  e.waitUntil(caches.keys()
    .then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

const NETWORK_FIRST = /(\/|index\.html|data\.js|manifest\.json)$/;

self.addEventListener('fetch', e => {
  if (e.request.method !== 'GET') return;
  const url = new URL(e.request.url);
  if (e.request.mode === 'navigate' || NETWORK_FIRST.test(url.pathname)) {
    e.respondWith(
      fetch(e.request).then(res => {
        const copy = res.clone();
        caches.open(CACHE).then(c => c.put(e.request, copy)).catch(() => {});
        return res;
      }).catch(() => caches.match(e.request).then(hit => hit || caches.match('./index.html')))
    );
    return;
  }
  e.respondWith(caches.match(e.request).then(hit => hit || fetch(e.request).then(res => {
    const copy = res.clone();
    caches.open(CACHE).then(c => c.put(e.request, copy)).catch(() => {});
    return res;
  })));
});
