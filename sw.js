/* 한국경영기술지도사 정보 레이더 (KTMC Info.Radar) — 오프라인 캐시 (로컬 서버·https 에서만 동작) */
/* 주의
   - 캐시 이름을 바꾸면 이전 캐시가 지워지고 새 파일을 받는다.
   - /api/* 요청(로그인·공고·사용자 관리)은 절대 캐시하지 않는다. 서비스워커가
     가로채지 않고 브라우저가 그대로 처리하게 둔다(비밀번호·토큰 응답 보관 금지).
   - 외부 오리진(Cloudflare Worker API)도 캐시하지 않는다.
   - index.html·config.js 는 네트워크 우선(실패 시 캐시).
   - 인증 모드 전환 후 data.js 는 저장소에서 빠졌으므로 미리 캐시 목록에 넣지 않는다(404 요청 방지). */
const CACHE = 'kmtca-radar-v2026-11-28f';
const ASSETS = ['./index.html', './config.js', './manifest.json', './icon-192.png', './icon-512.png'];

self.addEventListener('install', e => {
  e.waitUntil(
    caches.open(CACHE)
      // 한 파일이 없어도 설치가 통째로 실패하지 않도록 개별 처리
      .then(c => Promise.all(ASSETS.map(url => c.add(url).catch(() => {}))))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', e => {
  e.waitUntil(caches.keys()
    .then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

const NETWORK_FIRST = /(\/|index\.html|config\.js|data\.js|manifest\.json)$/;

self.addEventListener('fetch', e => {
  if (e.request.method !== 'GET') return;

  let url;
  try { url = new URL(e.request.url); } catch (err) { return; }

  // 1) API 는 절대 캐시하지 않는다 (same-origin /api/*, worker 오리진 모두)
  if (url.pathname.startsWith('/api/') || url.pathname.indexOf('/api/') !== -1) return;

  // 2) 다른 오리진(Cloudflare Worker·외부 링크)은 서비스워커가 다루지 않는다
  if (url.origin !== self.location.origin) return;

  if (e.request.mode === 'navigate' || NETWORK_FIRST.test(url.pathname)) {
    e.respondWith(
      fetch(e.request).then(res => {
        if (res && res.ok) {
          const copy = res.clone();
          caches.open(CACHE).then(c => c.put(e.request, copy)).catch(() => {});
        }
        return res;
      }).catch(() => caches.match(e.request).then(hit => hit || caches.match('./index.html')))
    );
    return;
  }

  e.respondWith(caches.match(e.request).then(hit => hit || fetch(e.request).then(res => {
    if (res && res.ok) {
      const copy = res.clone();
      caches.open(CACHE).then(c => c.put(e.request, copy)).catch(() => {});
    }
    return res;
  })));
});
