/* 경영지도사 · AX 공고 레이더 — 실행 설정
 * ------------------------------------------------------------
 * apiBase 가 비어 있으면 지금까지처럼 공개 data.js 로 동작한다(로그인 없음).
 * Cloudflare Worker 를 배포한 뒤 아래 apiBase 에 Worker 주소를 넣으면
 * 로그인 게이트 + 사용자 관리 모드로 전환된다.
 *
 * GitHub Pages 에 올릴 때는 이 파일만 고치면 되고, index.html 은 그대로 둔다.
 */
window.RADAR_CONFIG = {
  // 비어 있으면 공개 모드(기존 동작). Worker 주소를 넣으면 인증 모드.
  // 2026-11-28 배포: 경영지도사·AX 공고 레이더 API (Cloudflare Workers + KV)
  apiBase: "https://kmtca-radar-api.rickynas7.workers.dev"
};
