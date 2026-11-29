/**
 * 경영지도사 · AX 공고 레이더 — 인증/관리 API (Cloudflare Worker + KV)
 *
 * 구성
 *  - 사용자 저장: KV  key = "user:<username>"  value = JSON(해시·솔트·권한·활성·토큰버전)
 *  - 공고 데이터: KV  key = "radar_payload"    value = JSON({ meta, notices, courses, uploadedAt })
 *  - 비밀번호: PBKDF2-SHA256 100,000회 + 사용자별 16바이트 난수 솔트
 *  - 세션: HMAC-SHA256 서명 토큰(TOKEN_SECRET), 기본 만료 7일
 *
 * 필요한 바인딩/시크릿
 *  RADAR_KV          (KV namespace)
 *  TOKEN_SECRET      (secret, 필수) 세션 토큰 서명 키
 *  BOOTSTRAP_SECRET  (secret, 선택) 최초 관리자 생성용
 *  UPLOAD_SECRET     (secret, 선택) 수집기(collect.py)가 공고를 올릴 때 쓰는 키
 *
 * 메일 발송(아이디 찾기·비밀번호 재설정) — 아래 중 하나만 설정하면 동작한다.
 *  MAIL_WEBHOOK_URL  (선택) JSON POST 웹훅(Google Apps Script 웹 앱 등)
 *  MAIL_WEBHOOK_SECRET (선택) 웹훅 본문에 함께 보내는 검증용 문자열
 *  BREVO_API_KEY     (선택) Brevo v3 transactional email
 *  RESEND_API_KEY    (선택) Resend API
 *  MAIL_FROM         (Brevo·Resend 필수) 보내는 사람 주소(인증된 발신 도메인)
 *  MAIL_FROM_NAME    (선택) 보내는 사람 이름
 *  MAIL_TEST_MODE    (선택) 'true' 이면 실제 발송 대신 KV 아웃박스에 기록.
 *                    ENVIRONMENT=production 에서는 무시된다(운영 오발송·오보관 방지).
 *
 * 저장 키
 *  user:<username>          사용자 레코드
 *  email:<정규화 이메일>     → <username>  (아이디/비밀번호 찾기용 인덱스)
 *  reset:<username>         비밀번호 재설정 인증코드(해시·시도횟수, TTL 600초)
 *
 * 개인정보보호법 대응(2026-11-29)
 *  - 가입 시 만 14세 이상 확인 + 개인정보 수집·이용 동의를 필수로 받고,
 *    동의 사실과 시각을 사용자 레코드(privacyAgreed / privacyAgreedAt)에 남긴다.
 *  - 본인이 직접 탈퇴할 수 있다: DELETE /api/me (또는 POST /api/me/delete).
 *    현재 비밀번호를 확인한 뒤 사용자 레코드·이메일 인덱스·재설정 코드·로그인 시도 기록을
 *    KV에서 즉시 삭제한다(마지막 관리자 계정은 잠기지 않도록 보호).
 */

const USER_PREFIX = 'user:';
const EMAIL_PREFIX = 'email:';
const RESET_PREFIX = 'reset:';
const MAIL_OUTBOX_PREFIX = 'mail:outbox:';
const PAYLOAD_KEY = 'radar_payload';
const PAYLOAD_INFO_KEY = 'radar_payload_info';

const DEFAULT_SESSION_TTL = 7 * 24 * 60 * 60; // 7일
const PBKDF2_ITERATIONS = 100000;             // Workers WebCrypto 상한이 100,000
const PBKDF2_MIN_ITERATIONS = 1000;           // 아래 env 로 낮출 때의 하한
const PBKDF2_HASH = 'SHA-256';
const MIN_PASSWORD = 8;
const MAX_PASSWORD = 200;
const MAX_BODY_BYTES = 24 * 1024 * 1024;      // KV 값 상한(25MB)보다 여유 있게

const USERNAME_RE = /^[a-zA-Z0-9][a-zA-Z0-9._-]{2,31}$/;
// 셀프 가입 아이디는 소문자·숫자·_·- 3~24자로 제한한다(대소문자 혼동 방지)
const REGISTER_USERNAME_RE = /^[a-z0-9][a-z0-9_-]{2,23}$/;
// 본인이 직접 고치는 표시명 상한
const SELF_DISPLAY_NAME_MAX = 30;
const ROLES = new Set(['admin', 'user']);

// 로그인 실패 제한 (같은 아이디 + IP 기준)
const LOGIN_WINDOW_SEC = 10 * 60;
const LOGIN_MAX_FAILS = 10;

// 셀프 가입 제한 (같은 IP 기준 1시간)
const REGISTER_WINDOW_SEC = 60 * 60;
const REGISTER_MAX_PER_IP = 20;

// 이메일(아이디 찾기·비밀번호 재설정) 형식
const EMAIL_MAX = 254;
const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/;

// 비밀번호 재설정 인증코드
const RESET_CODE_TTL = 600;        // 10분
const RESET_MAX_TRIES = 5;

// 아이디 찾기·비밀번호 재설정 요청 제한 (메일 폭탄 방지)
const FIND_ID_WINDOW_SEC = 60 * 60;      // 1시간
const FIND_ID_MAX_PER_IP = 20;
const FIND_ID_MAX_PER_EMAIL = 5;
const FORGOT_WINDOW_SEC = 10 * 60;       // 10분
const FORGOT_MAX_PER_IP = 20;
const FORGOT_MAX_PER_USER = 5;
const RESET_WINDOW_SEC = 10 * 60;
const RESET_MAX_PER_IP = 30;

const BASE_ALLOWED_ORIGINS = ['https://rickynas1004.github.io'];

// 요청 처리 중 CORS 헤더 계산에 쓸 env(ALLOWED_ORIGINS). 스크립트(배포 버전)마다
// 바인딩이 고정이므로 fetch 진입에서 한 번 잡아 두고 재사용한다.
let RUNTIME_ENV = {};

/* ------------------------------------------------------------------ */
/* 공통 유틸                                                            */
/* ------------------------------------------------------------------ */

const enc = new TextEncoder();
const dec = new TextDecoder();

const json = (data, status = 200, origin) => {
  const headers = corsHeaders(origin);
  headers.set('Content-Type', 'application/json; charset=utf-8');
  headers.set('Cache-Control', 'no-store');
  return new Response(JSON.stringify(data), { status, headers });
};

const fail = (status, code, message, origin) =>
  json({ ok: false, error: code, message }, status, origin);

function corsHeaders(origin) {
  const h = new Headers();
  h.set('Access-Control-Allow-Methods', 'GET,POST,PATCH,DELETE,OPTIONS');
  h.set('Access-Control-Allow-Headers', 'Content-Type,Authorization,X-Upload-Secret');
  h.set('Access-Control-Max-Age', '86400');
  h.set('Vary', 'Origin');
  if (origin && isAllowedOrigin(origin, RUNTIME_ENV)) h.set('Access-Control-Allow-Origin', origin);
  return h;
}

function allowedOrigins(env) {
  const extra = String(env.ALLOWED_ORIGINS || '')
    .split(',').map(s => s.trim()).filter(Boolean);
  return BASE_ALLOWED_ORIGINS.concat(extra);
}

function isAllowedOrigin(origin, env = {}) {
  if (!origin) return false;
  if (allowedOrigins(env).includes(origin)) return true;
  // 로컬 테스트용 (http://localhost:8000, http://127.0.0.1:8080 …)
  return /^http:\/\/(localhost|127\.0\.0\.1)(:\d{1,5})?$/.test(origin);
}

function bytesToB64(bytes) {
  let s = '';
  for (let i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
  return btoa(s);
}

function b64ToBytes(b64) {
  const s = atob(b64);
  const out = new Uint8Array(s.length);
  for (let i = 0; i < s.length; i++) out[i] = s.charCodeAt(i);
  return out;
}

function toB64url(b64) {
  return b64.replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function fromB64url(s) {
  const p = String(s).replace(/-/g, '+').replace(/_/g, '/');
  const pad = p.length % 4 ? '='.repeat(4 - (p.length % 4)) : '';
  return p + pad;
}

const b64urlEncodeText = (text) => toB64url(bytesToB64(enc.encode(text)));
const b64urlDecodeText = (s) => dec.decode(b64ToBytes(fromB64url(s)));

function randomB64(bytesLen = 16) {
  const b = new Uint8Array(bytesLen);
  crypto.getRandomValues(b);
  return bytesToB64(b);
}

/** 길이가 같을 때만 상수 시간 비교 (문자열) */
function safeEqual(a, b) {
  if (typeof a !== 'string' || typeof b !== 'string') return false;
  if (a.length !== b.length) return false;
  let r = 0;
  for (let i = 0; i < a.length; i++) r |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return r === 0;
}

const nowSec = () => Math.floor(Date.now() / 1000);
const nowIso = () => new Date().toISOString();

function sessionTtl(env) {
  const n = parseInt(env.SESSION_TTL || '', 10);
  return Number.isFinite(n) && n >= 60 ? n : DEFAULT_SESSION_TTL;
}

async function readJsonBody(request) {
  const len = parseInt(request.headers.get('content-length') || '0', 10);
  if (Number.isFinite(len) && len > MAX_BODY_BYTES) {
    return { error: { status: 413, code: 'payload_too_large', message: '요청 본문이 너무 큽니다.' } };
  }
  const text = await request.text();
  if (text.length > MAX_BODY_BYTES) {
    return { error: { status: 413, code: 'payload_too_large', message: '요청 본문이 너무 큽니다.' } };
  }
  if (!text) return { body: {} };
  try {
    return { body: JSON.parse(text) };
  } catch {
    return { error: { status: 400, code: 'invalid_json', message: 'JSON 형식이 올바르지 않습니다.' } };
  }
}

/* ------------------------------------------------------------------ */
/* 비밀번호 해시 (PBKDF2-SHA256)                                        */
/* ------------------------------------------------------------------ */

async function derivePassword(password, saltB64, iterations = PBKDF2_ITERATIONS) {
  const key = await crypto.subtle.importKey('raw', enc.encode(password), 'PBKDF2', false, ['deriveBits']);
  const bits = await crypto.subtle.deriveBits(
    { name: 'PBKDF2', salt: b64ToBytes(saltB64), iterations, hash: PBKDF2_HASH },
    key,
    256
  );
  return bytesToB64(new Uint8Array(bits));
}

/** 새 비밀번호를 해시할 때 쓸 반복 횟수 (기본 100,000 / env PBKDF2_ITERATIONS 로 조절) */
function pbkdf2Iterations(env) {
  const n = parseInt((env && env.PBKDF2_ITERATIONS) || '', 10);
  if (Number.isFinite(n) && n >= PBKDF2_MIN_ITERATIONS) return Math.min(n, PBKDF2_ITERATIONS);
  return PBKDF2_ITERATIONS;
}

async function makePasswordRecord(password, env) {
  const salt = randomB64(16);
  const iterations = pbkdf2Iterations(env);
  const hash = await derivePassword(password, salt, iterations);
  return { algo: 'PBKDF2-SHA256', iterations, salt, hash };
}

async function verifyPassword(password, user) {
  if (!user || !user.salt || !user.hash) return false;
  const iterations = user.iterations || PBKDF2_ITERATIONS;
  const derived = await derivePassword(password, user.salt, iterations);
  return safeEqual(derived, user.hash);
}

/* ------------------------------------------------------------------ */
/* 비밀번호 재설정 인증코드                                              */
/*  6자리 숫자를 만들어 SHA-256(사용자아이디:솔트:코드) 해시로만 저장한다. */
/* ------------------------------------------------------------------ */

async function sha256Hex(text) {
  const bits = await crypto.subtle.digest('SHA-256', enc.encode(text));
  const bytes = new Uint8Array(bits);
  let out = '';
  for (let i = 0; i < bytes.length; i++) out += bytes[i].toString(16).padStart(2, '0');
  return out;
}

/** 000000~999999 균등 추출(6자리, 앞자리 0 유지) */
function generateResetCode() {
  const buf = new Uint32Array(1);
  for (let i = 0; i < 20; i++) {
    crypto.getRandomValues(buf);
    const v = buf[0];
    // 4,294,000,000 미만만 받아 나머지 연산 편향을 줄인다
    if (v < 4294000000) return String(v % 1000000).padStart(6, '0');
  }
  return String(buf[0] % 1000000).padStart(6, '0');
}

async function hashResetCode(username, salt, code) {
  return await sha256Hex(`${username}:${salt}:${String(code)}`);
}

/* ------------------------------------------------------------------ */
/* 세션 토큰 (HMAC-SHA256)                                              */
/* ------------------------------------------------------------------ */

async function hmacSign(data, secret) {
  const key = await crypto.subtle.importKey('raw', enc.encode(secret), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  const sig = await crypto.subtle.sign('HMAC', key, enc.encode(data));
  return toB64url(bytesToB64(new Uint8Array(sig)));
}

async function signToken(user, env) {
  if (!env.TOKEN_SECRET) throw new Error('TOKEN_SECRET is not configured');
  const iat = nowSec();
  const body = {
    u: user.username,
    pv: user.tokenVersion || 1,
    iat,
    exp: iat + sessionTtl(env),
  };
  const payload = b64urlEncodeText(JSON.stringify(body));
  const sig = await hmacSign(payload, env.TOKEN_SECRET);
  return { token: `${payload}.${sig}`, expiresAt: body.exp, issuedAt: body.iat };
}

async function verifyToken(token, env) {
  if (!env.TOKEN_SECRET) return null;
  const parts = String(token || '').split('.');
  if (parts.length !== 2) return null;
  const [payload, sig] = parts;
  const expected = await hmacSign(payload, env.TOKEN_SECRET);
  if (!safeEqual(sig, expected)) return null;
  let body;
  try {
    body = JSON.parse(b64urlDecodeText(payload));
  } catch {
    return null;
  }
  if (!body || typeof body.u !== 'string' || typeof body.exp !== 'number') return null;
  if (body.exp <= nowSec()) return null;
  return body;
}

/* ------------------------------------------------------------------ */
/* 사용자 저장소 (KV)                                                   */
/* ------------------------------------------------------------------ */

async function getUser(env, username) {
  const raw = await env.RADAR_KV.get(USER_PREFIX + username);
  if (!raw) return null;
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

async function putUser(env, user) {
  await env.RADAR_KV.put(USER_PREFIX + user.username, JSON.stringify(user));
}

async function deleteUser(env, username) {
  await env.RADAR_KV.delete(USER_PREFIX + username);
}

async function listUsers(env) {
  const out = [];
  let cursor;
  for (let guard = 0; guard < 50; guard++) {
    const page = await env.RADAR_KV.list({ prefix: USER_PREFIX, cursor, limit: 1000 });
    for (const k of page.keys) {
      const raw = await env.RADAR_KV.get(k.name);
      if (!raw) continue;
      try { out.push(JSON.parse(raw)); } catch { /* skip broken record */ }
    }
    if (page.list_complete) break;
    cursor = page.cursor;
    if (!cursor) break;
  }
  out.sort((a, b) => String(a.username).localeCompare(String(b.username)));
  return out;
}

/** 비밀번호 해시·솔트를 뺀 공개용 사용자 정보 */
function publicUser(u) {
  return {
    username: u.username,
    displayName: u.displayName || u.username,
    email: u.email || null,
    role: u.role === 'admin' ? 'admin' : 'user',
    active: u.active !== false,
    mustChangePassword: !!u.mustChangePassword,
    privacyAgreed: !!u.privacyAgreed,
    privacyAgreedAt: u.privacyAgreedAt || null,
    createdAt: u.createdAt || null,
    updatedAt: u.updatedAt || null,
    lastLoginAt: u.lastLoginAt || null,
  };
}

async function countActiveAdmins(env) {
  const users = await listUsers(env);
  return users.filter(u => u.role === 'admin' && u.active !== false).length;
}

/* ------------------------------------------------------------------ */
/* 이메일 (정규화 · 인덱스)                                             */
/* ------------------------------------------------------------------ */

function normalizeEmail(v) {
  return String(v ?? '').trim().toLowerCase();
}

function validateEmail(v, { required = false } = {}) {
  const s = normalizeEmail(v);
  if (!s) return required ? { error: '이메일을 입력하세요.' } : { value: null };
  if (s.length > EMAIL_MAX) return { error: '이메일이 너무 깁니다.' };
  if (!EMAIL_RE.test(s)) return { error: '이메일 형식이 올바르지 않습니다.' };
  return { value: s };
}

async function getEmailOwner(env, email) {
  const e = normalizeEmail(email);
  if (!e) return null;
  const raw = await env.RADAR_KV.get(EMAIL_PREFIX + e);
  return raw ? String(raw) : null;
}

async function setEmailIndex(env, email, username) {
  const e = normalizeEmail(email);
  if (!e) return;
  await env.RADAR_KV.put(EMAIL_PREFIX + e, String(username));
}

/** 이메일 인덱스를 지운다. 그 이메일이 다른 사용자 것으로 바뀌었으면 건드리지 않는다. */
async function clearEmailIndex(env, email, username) {
  const e = normalizeEmail(email);
  if (!e) return;
  const owner = await getEmailOwner(env, e);
  if (!owner || owner === username) await env.RADAR_KV.delete(EMAIL_PREFIX + e);
}

/**
 * 이메일로 사용자 찾기. 인덱스를 먼저 보고, 인덱스가 없거나 어긋나 있으면
 * (예: 예전에 저장된 레코드) 사용자 목록을 한 번 흘어 찾은 뒤 인덱스를 고쳐 둔다.
 */
async function findUserByEmail(env, email) {
  const e = normalizeEmail(email);
  if (!e) return null;
  const owner = await getEmailOwner(env, e);
  if (owner) {
    const user = await getUser(env, owner);
    if (user && normalizeEmail(user.email) === e) return user;
  }
  const users = await listUsers(env);
  const hit = users.find(u => normalizeEmail(u.email) === e);
  if (hit) { await setEmailIndex(env, e, hit.username); return hit; }
  return null;
}

/** 사용자 레코드의 이메일을 바꾸거나 지울 때 인덱스를 함께 맞춘다. */
async function syncEmailIndex(env, prevEmail, user) {
  const nextEmail = normalizeEmail(user.email);
  const oldEmail = normalizeEmail(prevEmail);
  if (nextEmail) await setEmailIndex(env, nextEmail, user.username);
  if (oldEmail && oldEmail !== nextEmail) await clearEmailIndex(env, oldEmail, user.username);
}

async function authenticate(request, env) {
  const header = (request.headers.get('Authorization') || '').trim();
  const m = /^Bearer\s+(.+)$/i.exec(header);
  if (!m) return { error: 'no_token' };
  const payload = await verifyToken(m[1], env);
  if (!payload) return { error: 'invalid_token' };
  const user = await getUser(env, payload.u);
  if (!user) return { error: 'user_not_found' };
  if (user.active === false) return { error: 'inactive' };
  if ((user.tokenVersion || 1) !== (payload.pv || 1)) return { error: 'stale_token' };
  return { user, payload };
}

function authErrorResponse(err, origin) {
  if (err === 'inactive') return fail(403, 'inactive', '사용이 중지된 계정입니다. 관리자에게 문의하세요.', origin);
  if (err === 'no_token' || err === 'invalid_token' || err === 'stale_token' || err === 'user_not_found') {
    const messages = {
      no_token: '로그인이 필요합니다.',
      invalid_token: '로그인 정보가 만료되었습니다. 다시 로그인하세요.',
      stale_token: '비밀번호가 변경되었습니다. 다시 로그인하세요.',
      user_not_found: '계정을 찾을 수 없습니다.',
    };
    return fail(401, err, messages[err], origin);
  }
  return fail(401, 'unauthorized', '인증에 실패했습니다.', origin);
}

/* ------------------------------------------------------------------ */
/* 입력 검증                                                            */
/* ------------------------------------------------------------------ */

function validateUsername(v) {
  const s = String(v || '').trim();
  if (!USERNAME_RE.test(s)) {
    return { error: '아이디는 영문·숫자로 시작하는 3~32자(영문/숫자/._-)여야 합니다.' };
  }
  return { value: s };
}

function validateDisplayName(v, fallback) {
  const s = String(v ?? '').trim();
  if (!s) return { value: fallback };
  if (s.length > 40) return { error: '이름은 40자 이내로 입력하세요.' };
  return { value: s };
}

/** 셀프 가입 아이디: 영문 소문자·숫자·_·- 로 시작해 3~24자 */
function validateRegisterUsername(v) {
  const s = String(v || '').trim().toLowerCase();
  if (!REGISTER_USERNAME_RE.test(s)) {
    return { error: '아이디는 영문 소문자·숫자·_·- 로 3~24자여야 합니다.' };
  }
  return { value: s };
}

/** 본인이 직접 입력하는 표시명: 1~30자 필수 */
function validateSelfDisplayName(v) {
  const s = String(v ?? '').trim();
  if (!s) return { error: '이름을 입력하세요.' };
  if (s.length > SELF_DISPLAY_NAME_MAX) {
    return { error: `이름은 ${SELF_DISPLAY_NAME_MAX}자 이내로 입력하세요.` };
  }
  return { value: s };
}

function validatePassword(v) {
  const s = String(v ?? '');
  if (s.length < MIN_PASSWORD) return { error: `비밀번호는 ${MIN_PASSWORD}자 이상이어야 합니다.` };
  if (s.length > MAX_PASSWORD) return { error: `비밀번호는 ${MAX_PASSWORD}자 이내여야 합니다.` };
  return { value: s };
}

/**
 * 개인정보 수집·이용 동의 여부.
 *  - 본문의 privacyAgreed(또는 privacyConsent)가 true 일 때만 동의한 것으로 본다.
 *  - 문자열 'true'·'on' 은 체크박스 폼 전송 호환을 위해 허용한다.
 */
function privacyConsented(body) {
  const v = body.privacyAgreed !== undefined ? body.privacyAgreed : body.privacyConsent;
  return v === true || v === 'true' || v === 'on' || v === 1;
}

function validateRole(v, fallback = 'user') {
  const s = String(v ?? '').trim() || fallback;
  if (!ROLES.has(s)) return { error: "권한은 'admin' 또는 'user'만 가능합니다." };
  return { value: s };
}

/* ------------------------------------------------------------------ */
/* 로그인 실패 제한                                                     */
/* ------------------------------------------------------------------ */

function clientIp(request) {
  return request.headers.get('CF-Connecting-IP') || request.headers.get('X-Forwarded-For') || 'unknown';
}

async function loginThrottle(env, key) {
  const raw = await env.RADAR_KV.get(key);
  if (!raw) return { blocked: false, fails: 0 };
  try {
    const rec = JSON.parse(raw);
    if (rec.until && rec.until > nowSec()) return { blocked: true, fails: rec.fails || 0, until: rec.until };
    return { blocked: false, fails: rec.fails || 0 };
  } catch {
    return { blocked: false, fails: 0 };
  }
}

async function bumpLoginFail(env, key, fails) {
  const n = fails + 1;
  const rec = { fails: n, until: n >= LOGIN_MAX_FAILS ? nowSec() + LOGIN_WINDOW_SEC : 0 };
  await env.RADAR_KV.put(key, JSON.stringify(rec), { expirationTtl: LOGIN_WINDOW_SEC });
  return rec;
}

/** 셀프 가입 횟수 제한 (같은 IP 1시간에 REGISTER_MAX_PER_IP 회) */
async function registerThrottle(env, ip) {
  const key = `rl:register:${ip || 'unknown'}`;
  const raw = await env.RADAR_KV.get(key);
  let n = 0;
  if (raw) {
    try { n = parseInt(JSON.parse(raw).n, 10) || 0; } catch { n = 0; }
  }
  return { key, n, blocked: n >= REGISTER_MAX_PER_IP };
}

async function bumpRegister(env, key, n) {
  await env.RADAR_KV.put(key, JSON.stringify({ n: n + 1 }), { expirationTtl: REGISTER_WINDOW_SEC });
}

/**
 * 일반 요청 횟수 제한. 호출할 때마다 카운트가 올라가고(슬라이딩 윈도우),
 * max 를 넘으면 blocked=true. 아이디 찾기·비밀번호 재설정처럼 메일을 보내는
 * 경로에서 메일 폭탄을 막는 데 쓴다.
 */
async function hitRateLimit(env, key, max, windowSec) {
  const raw = await env.RADAR_KV.get(key);
  let n = 0;
  if (raw) {
    try { n = parseInt(JSON.parse(raw).n, 10) || 0; } catch { n = 0; }
  }
  const next = n + 1;
  await env.RADAR_KV.put(key, JSON.stringify({ n: next, at: nowSec() }), { expirationTtl: windowSec });
  return { blocked: next > max, n: next, remaining: Math.max(0, max - n) };
}

/* ------------------------------------------------------------------ */
/* 메일 발송 (웹훅 · Brevo · Resend · 로컬 테스트)                        */
/* ------------------------------------------------------------------ */

const FIND_ID_MESSAGE = '등록된 이메일이라면 아이디 안내 메일을 보냈습니다.';
const FORGOT_MESSAGE = '등록된 아이디와 이메일이 일치하면 인증코드를 보냈습니다. 메일함을 확인하세요.';
const MAIL_NOT_READY_MESSAGE = '메일 발송 설정이 아직 완료되지 않아 안내 메일을 보낼 수 없습니다. 관리자에게 문의하세요.';

/** 로컬 테스트 모드: 개발/테스트 환경에서만 인정하고 운영(production)에서는 무시한다. */
function mailTestAllowed(env) {
  const on = String(env.MAIL_TEST_MODE || '').toLowerCase() === 'true';
  const envName = String(env.ENVIRONMENT || '').toLowerCase();
  return on && envName !== 'production';
}

function mailStatus(env) {
  if (mailTestAllowed(env)) return { configured: true, transport: 'test' };
  if (String(env.MAIL_WEBHOOK_URL || '').trim()) return { configured: true, transport: 'webhook' };
  if (String(env.BREVO_API_KEY || '').trim()) {
    if (!String(env.MAIL_FROM || '').trim()) {
      return { configured: false, transport: 'brevo', reason: 'MAIL_FROM(보내는 사람 주소)이 없습니다.' };
    }
    return { configured: true, transport: 'brevo' };
  }
  if (String(env.RESEND_API_KEY || '').trim()) {
    if (!String(env.MAIL_FROM || '').trim()) {
      return { configured: false, transport: 'resend', reason: 'MAIL_FROM(보내는 사람 주소)이 없습니다.' };
    }
    return { configured: true, transport: 'resend' };
  }
  return {
    configured: false,
    transport: null,
    reason: '메일 발송 수단(MAIL_WEBHOOK_URL · BREVO_API_KEY · RESEND_API_KEY)이 설정되지 않았습니다.',
  };
}

function mailFrom(env) {
  return String(env.MAIL_FROM || '').trim();
}

function mailFromName(env, fallback = '한국경영기술지도사 정보 레이더') {
  return String(env.MAIL_FROM_NAME || '').trim() || fallback;
}

function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

/** 제목·본문만 받는 간단한 메일 HTML (외부 리소스 없이 인라인 스타일) */
function mailHtml({ heading, lines = [], code = null, footnote = '' }) {
  const body = lines.map(l => `<p style="margin:0 0 10px;font-size:14px;line-height:1.7;color:#334155">${escapeHtml(l)}</p>`).join('');
  const codeBox = code
    ? `<div style="margin:16px 0;padding:14px 0;text-align:center;background:#f1f5f9;border-radius:10px;font-size:28px;font-weight:800;letter-spacing:8px;color:#0b2545">${escapeHtml(code)}</div>`
    : '';
  return `<!doctype html><html lang="ko"><body style="margin:0;background:#f4f6fa;padding:24px">`
    + `<div style="max-width:520px;margin:0 auto;background:#fff;border-radius:14px;padding:24px;font-family:'Apple SD Gothic Neo','Malgun Gothic','Noto Sans KR',sans-serif">`
    + `<div style="font-size:12px;font-weight:800;color:#0d9488;letter-spacing:.4px">KTMC INFO.RADAR</div>`
    + `<h2 style="margin:8px 0 14px;font-size:18px;color:#0b2545">${escapeHtml(heading)}</h2>`
    + body + codeBox
    + (footnote ? `<p style="margin:16px 0 0;font-size:11px;color:#94a3b8;line-height:1.6">${escapeHtml(footnote)}</p>` : '')
    + `</div></body></html>`;
}

function mailForFindId(user) {
  const name = user.displayName || user.username;
  return {
    to: normalizeEmail(user.email),
    subject: '[정보 레이더] 아이디 안내',
    text: `${name} 님, 안녕하세요.\n\n한국경영기술지도사 정보 레이더에서 아이디를 안내드립니다.\n\n  아이디: ${user.username}\n\n이 메일은 '아이디 찾기'를 요청하셨을 때 발송됩니다. 본인이 요청하지 않았다면 이 메일을 무시하세요.\n\n— 한국경영기술지도사 정보 레이더 (KTMC Info.Radar)`,
    html: mailHtml({
      heading: '아이디 안내',
      lines: [`${name} 님, 안녕하세요.`, '요청하신 이메일로 등록된 아이디는 다음과 같습니다.'],
      code: user.username,
      footnote: "이 메일은 '아이디 찾기'를 요청하셨을 때 발송됩니다. 본인이 요청하지 않았다면 이 메일을 무시하세요.",
    }),
  };
}

function mailForResetCode(user, code) {
  const name = user.displayName || user.username;
  return {
    to: normalizeEmail(user.email),
    subject: '[정보 레이더] 비밀번호 재설정 인증코드',
    text: `${name} 님, 안녕하세요.\n\n비밀번호 재설정 인증코드는 다음과 같습니다.\n\n  인증코드: ${code}\n\n이 코드는 10분 동안 유효하며, 5회까지 입력할 수 있습니다.\n본인이 요청하지 않았다면 비밀번호는 그대로이며, 이 메일을 무시하시면 됩니다.\n\n— 한국경영기술지도사 정보 레이더 (KTMC Info.Radar)`,
    html: mailHtml({
      heading: '비밀번호 재설정 인증코드',
      lines: [`${name} 님, 안녕하세요.`, '아래 6자리 인증코드를 비밀번호 재설정 화면에 입력하세요.'],
      code,
      footnote: '이 코드는 10분 동안 유효하며 5회까지 입력할 수 있습니다. 본인이 요청하지 않았다면 비밀번호는 그대로이며, 이 메일을 무시하시면 됩니다.',
    }),
  };
}

/** 로컬 테스트 아웃박스: 실제 발송 대신 KV 에 남긴다(1시간 보관). */
async function recordTestMail(env, msg) {
  const id = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  const rec = {
    id,
    to: normalizeEmail(msg.to),
    subject: msg.subject || '',
    text: msg.text || '',
    html: msg.html || '',
    createdAt: nowIso(),
  };
  await env.RADAR_KV.put(MAIL_OUTBOX_PREFIX + id, JSON.stringify(rec), { expirationTtl: 3600 });
  // wrangler dev 로그에서도 바로 확인할 수 있게 남긴다
  console.log(JSON.stringify({ event: 'mail_test_outbox', id, to: rec.to, subject: rec.subject }));
  return { transport: 'test', id };
}

async function sendMail(env, msg) {
  const st = mailStatus(env);
  if (!st.configured) {
    const err = new Error(st.reason || '메일 발송 설정이 없습니다.');
    err.code = 'mail_not_configured';
    throw err;
  }
  const to = normalizeEmail(msg.to);
  if (!to) throw new Error('받는 사람 이메일이 없습니다.');

  if (st.transport === 'test') return await recordTestMail(env, { ...msg, to });

  if (st.transport === 'webhook') {
    const res = await fetch(env.MAIL_WEBHOOK_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        to,
        subject: msg.subject || '',
        text: msg.text || '',
        html: msg.html || '',
        secret: String(env.MAIL_WEBHOOK_SECRET || ''),
      }),
    });
    if (!res.ok) throw new Error(`mail_webhook_${res.status}`);
    return { transport: 'webhook', status: res.status };
  }

  if (st.transport === 'brevo') {
    const res = await fetch('https://api.brevo.com/v3/smtp/email', {
      method: 'POST',
      headers: {
        'api-key': String(env.BREVO_API_KEY),
        'Content-Type': 'application/json',
        accept: 'application/json',
      },
      body: JSON.stringify({
        sender: { email: mailFrom(env), name: mailFromName(env) },
        to: [{ email: to }],
        subject: msg.subject || '',
        textContent: msg.text || '',
        htmlContent: msg.html || '',
      }),
    });
    if (!res.ok) {
      const detail = await res.text().catch(() => '');
      throw new Error(`mail_brevo_${res.status}${detail ? ' ' + detail.slice(0, 200) : ''}`);
    }
    return { transport: 'brevo', status: res.status };
  }

  if (st.transport === 'resend') {
    const res = await fetch('https://api.resend.com/emails', {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${String(env.RESEND_API_KEY)}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({
        from: `${mailFromName(env)} <${mailFrom(env)}>`,
        to: [to],
        subject: msg.subject || '',
        text: msg.text || '',
        html: msg.html || '',
      }),
    });
    if (!res.ok) {
      const detail = await res.text().catch(() => '');
      throw new Error(`mail_resend_${res.status}${detail ? ' ' + detail.slice(0, 200) : ''}`);
    }
    return { transport: 'resend', status: res.status };
  }

  throw new Error('알 수 없는 메일 전송 수단입니다.');
}

/** 발송 실패가 응답을 바꾸지 않도록(계정 존재 여부 노출 방지) 조용히 실패시킨다. */
async function sendMailQuietly(env, msg) {
  try {
    const r = await sendMail(env, msg);
    return { ok: true, ...r };
  } catch (err) {
    console.log(JSON.stringify({
      event: 'mail_send_failed',
      transport: mailStatus(env).transport,
      to: normalizeEmail(msg && msg.to),
      error: err && err.message ? err.message : String(err),
    }));
    return { ok: false, error: err && err.message ? err.message : String(err) };
  }
}

/* ------------------------------------------------------------------ */
/* 라우트                                                              */
/* ------------------------------------------------------------------ */

async function handleHealth(request, env, origin) {
  let info = null;
  try {
    const raw = await env.RADAR_KV.get(PAYLOAD_INFO_KEY);
    if (raw) info = JSON.parse(raw);
  } catch { /* ignore */ }
  return json({
    ok: true,
    service: 'kmtca-radar-api',
    now: nowIso(),
    environment: env.ENVIRONMENT || 'development',
    passwordHashing: { algo: 'PBKDF2-SHA256', iterations: pbkdf2Iterations(env) },
    mail: (() => { const m = mailStatus(env); return m.configured
      ? { configured: true, transport: m.transport }
      : { configured: false, transport: m.transport || null, reason: m.reason || null }; })(),
    data: info
      ? { uploadedAt: info.uploadedAt || null, notices: info.count || 0, courses: info.courses || 0 }
      : { uploadedAt: null, notices: 0, courses: 0 },
  }, 200, origin);
}

async function handleLogin(request, env, origin) {
  const { body, error } = await readJsonBody(request);
  if (error) return fail(error.status, error.code, error.message, origin);

  const usernameRaw = String(body.username || '').trim();
  const password = String(body.password || '');
  if (!usernameRaw || !password) {
    return fail(400, 'missing_fields', '아이디와 비밀번호를 모두 입력하세요.', origin);
  }

  const throttleKey = `rl:login:${usernameRaw.toLowerCase()}:${clientIp(request)}`;
  const throttle = await loginThrottle(env, throttleKey);
  if (throttle.blocked) {
    return fail(429, 'too_many_attempts', '로그인 시도가 너무 많습니다. 10분 뒤에 다시 시도하세요.', origin);
  }

  const user = await getUser(env, usernameRaw);
  if (!user) {
    // 없는 아이디도 같은 시간이 걸리도록 더미 해시를 한 번 계산한다(계정 존재 여부 노출 방지)
    await derivePassword(password, 'AAAAAAAAAAAAAAAAAAAAAA==');
  }
  const okPassword = user ? await verifyPassword(password, user) : false;

  if (!user || !okPassword) {
    await bumpLoginFail(env, throttleKey, throttle.fails || 0);
    return fail(401, 'invalid_credentials', '아이디 또는 비밀번호가 올바르지 않습니다.', origin);
  }
  if (user.active === false) {
    return fail(403, 'inactive', '사용이 중지된 계정입니다. 관리자에게 문의하세요.', origin);
  }

  await env.RADAR_KV.delete(throttleKey).catch(() => {});
  user.lastLoginAt = nowIso();
  await putUser(env, user);

  const { token, expiresAt } = await signToken(user, env);
  return json({
    ok: true,
    token,
    expiresAt,
    user: publicUser(user),
  }, 200, origin);
}

async function handleMe(request, env, origin, auth) {
  return json({
    ok: true,
    user: publicUser(auth.user),
    session: { exp: auth.payload.exp, iat: auth.payload.iat },
  }, 200, origin);
}

async function handleChangePassword(request, env, origin, auth) {
  const { body, error } = await readJsonBody(request);
  if (error) return fail(error.status, error.code, error.message, origin);

  const current = String(body.currentPassword ?? body.current ?? '');
  const next = validatePassword(body.newPassword ?? body.password);
  if (next.error) return fail(400, 'weak_password', next.error, origin);
  if (current === next.value) {
    return fail(400, 'same_password', '이전과 다른 비밀번호를 입력하세요.', origin);
  }
  const ok = await verifyPassword(current, auth.user);
  if (!ok) return fail(400, 'invalid_current_password', '현재 비밀번호가 올바르지 않습니다.', origin);

  const rec = await makePasswordRecord(next.value, env);
  const user = {
    ...auth.user,
    ...rec,
    mustChangePassword: false,
    tokenVersion: (auth.user.tokenVersion || 1) + 1, // 다른 기기 세션 무효화
    updatedAt: nowIso(),
  };
  await putUser(env, user);

  // 현재 기기는 계속 쓸 수 있도록 새 토큰 발급
  const { token, expiresAt } = await signToken(user, env);
  return json({ ok: true, token, expiresAt, user: publicUser(user) }, 200, origin);
}

/* ------------------------------------------------------------------ */
/* 셀프 가입 · 내 정보 수정                                            */
/* ------------------------------------------------------------------ */

/**
 * POST /api/register  (공개)
 *  - 입력: username(소문자·숫자·_·- 3~24자), displayName(1~30자), email(필수), password(8자 이상)
 *  - role: user / active: true / mustChangePassword: false 로 저장하고 바로 세션 발급
 */
async function handleRegister(request, env, origin) {
  const ip = clientIp(request);
  const throttle = await registerThrottle(env, ip);
  if (throttle.blocked) {
    return fail(429, 'too_many_requests', '가입 요청이 너무 많습니다. 잠시 후 다시 시도하세요.', origin);
  }
  await bumpRegister(env, throttle.key, throttle.n);

  const { body, error } = await readJsonBody(request);
  if (error) return fail(error.status, error.code, error.message, origin);

  const u = validateRegisterUsername(body.username);
  if (u.error) return fail(400, 'invalid_username', u.error, origin);
  const d = validateSelfDisplayName(body.displayName);
  if (d.error) return fail(400, 'invalid_display_name', d.error, origin);
  const e = validateEmail(body.email, { required: true });
  if (e.error) return fail(400, 'invalid_email', e.error, origin);
  const p = validatePassword(body.password ?? body.newPassword);
  if (p.error) return fail(400, 'weak_password', p.error, origin);

  // 개인정보보호법: 만 14세 이상 확인 + 수집·이용 동의는 필수(체크하지 않으면 가입 불가)
  if (!privacyConsented(body)) {
    return fail(400, 'privacy_consent_required', '개인정보 수집·이용에 동의해야 가입할 수 있습니다.', origin);
  }
  if (body.ageOver14 === false || body.age14Agreed === false) {
    return fail(400, 'age_restricted', '만 14세 미만은 가입할 수 없습니다.', origin);
  }

  if (await getUser(env, u.value)) {
    return fail(409, 'user_exists', `이미 '${u.value}' 아이디가 있습니다. 다른 아이디를 입력하세요.`, origin);
  }
  const emailOwner = await getEmailOwner(env, e.value);
  if (emailOwner && await getUser(env, emailOwner)) {
    return fail(409, 'email_exists', '이미 사용 중인 이메일입니다. 다른 이메일을 입력하거나 비밀번호를 재설정하세요.', origin);
  }

  const rec = await makePasswordRecord(p.value, env);
  const ts = nowIso();
  const user = {
    username: u.value,
    displayName: d.value,
    email: e.value,
    role: 'user',
    active: true,
    ...rec,
    tokenVersion: 1,
    mustChangePassword: false,
    // 동의 이력(누가 언제 동의했는지) — 분쟁 시 근거 자료
    privacyAgreed: true,
    privacyAgreedAt: ts,
    ...(body.ageOver14 === true || body.age14Agreed === true ? { ageOver14: true } : {}),
    createdAt: ts,
    updatedAt: ts,
    lastLoginAt: ts,
    createdBy: 'self-register',
  };
  await putUser(env, user);
  await setEmailIndex(env, e.value, u.value);

  const { token, expiresAt } = await signToken(user, env);
  return json({ ok: true, token, expiresAt, user: publicUser(user) }, 201, origin);
}

/**
 * PATCH /api/me  ·  POST /api/me/profile  (로그인 필요)
 *  - displayName: 본인 이름 직접 수정 (1~30자)
 *  - email: 본인 이메일 등록·변경·삭제(빈 값). 아이디/비밀번호를 찾는 통로이라
 *           현재 비밀번호를 함께 받아 확인한다.
 *  - newPassword + currentPassword: 현재 비밀번호 확인 후 변경(선택)
 */
async function handleUpdateMe(request, env, origin, auth) {
  const { body, error } = await readJsonBody(request);
  if (error) return fail(error.status, error.code, error.message, origin);

  const next = { ...auth.user };
  const prevEmail = normalizeEmail(auth.user.email);
  const changes = [];
  const currentPassword = () => String(body.currentPassword ?? body.current ?? '');

  if (body.displayName !== undefined) {
    const d = validateSelfDisplayName(body.displayName);
    if (d.error) return fail(400, 'invalid_display_name', d.error, origin);
    if (d.value !== (auth.user.displayName || auth.user.username)) {
      next.displayName = d.value;
      changes.push('displayName');
    }
  }

  // 이메일 변경 여부 판단 (빈 문자열이면 이메일 삭제)
  let nextEmail = prevEmail;
  let emailChanged = false;
  if (body.email !== undefined) {
    const e = validateEmail(body.email);
    if (e.error) return fail(400, 'invalid_email', e.error, origin);
    nextEmail = e.value || '';
    if (nextEmail !== prevEmail) {
      if (nextEmail) {
        const owner = await getEmailOwner(env, nextEmail);
        if (owner && owner !== auth.user.username) {
          return fail(409, 'email_exists', '이미 다른 계정에서 사용 중인 이메일입니다.', origin);
        }
      }
      emailChanged = true;
    }
  }

  const newPassword = body.newPassword ?? body.password;
  const wantPassword = !(newPassword === undefined || newPassword === null || newPassword === '');
  let nextPassword = null;
  if (wantPassword) {
    const p = validatePassword(newPassword);
    if (p.error) return fail(400, 'weak_password', p.error, origin);
    if (p.value === currentPassword()) {
      return fail(400, 'same_password', '이전과 다른 비밀번호를 입력하세요.', origin);
    }
    nextPassword = p.value;
  }

  if (emailChanged || wantPassword) {
    const cur = currentPassword();
    if (!cur) {
      return fail(400, 'missing_current_password',
        emailChanged && !wantPassword
          ? '이메일을 바꾸려면 현재 비밀번호를 입력하세요.'
          : '현재 비밀번호를 입력하세요.', origin);
    }
    if (!(await verifyPassword(cur, auth.user))) {
      return fail(400, 'invalid_current_password', '현재 비밀번호가 올바르지 않습니다.', origin);
    }
  }

  if (emailChanged) {
    if (nextEmail) next.email = nextEmail;
    else delete next.email;
    changes.push('email');
  }

  if (nextPassword) {
    Object.assign(next, await makePasswordRecord(nextPassword, env));
    next.mustChangePassword = false;
    next.passwordChangedAt = nowIso();
    next.tokenVersion = (auth.user.tokenVersion || 1) + 1; // 다른 기기 세션 무효화
    changes.push('password');
  }

  if (!changes.length) {
    return fail(400, 'no_changes', '변경할 내용이 없습니다.', origin);
  }

  next.updatedAt = nowIso();
  await putUser(env, next);
  if (emailChanged) await syncEmailIndex(env, prevEmail, next);

  const res = { ok: true, user: publicUser(next), changes };
  // 비밀번호를 바꿨으면 현재 기기는 새 토큰으로 계속 쓴다
  if (changes.includes('password')) {
    const t = await signToken(next, env);
    res.token = t.token;
    res.expiresAt = t.expiresAt;
  }
  return json(res, 200, origin);
}

/**
 * DELETE /api/me  ·  POST /api/me/delete  (로그인 필요)
 *  - 본인 회원 탈퇴 = 개인정보 즉시 파기
 *  - 현재 비밀번호를 받아 본인 확인한 뒤, 이 사용자의 모든 개인정보를 KV 에서 지운다.
 *      user:<username>, email:<이메일> 인덱스, reset:<username>,
 *      로그인 실패 기록(rl:login:<username>:*), 비밀번호 재설정 요청 기록(rl:forgot:user:<username>)
 *  - 마지막 남은 활성 관리자는 실수로 잠기지 않도록 탈퇴를 막고 안내한다.
 */
async function handleDeleteMe(request, env, origin, auth) {
  const { body, error } = await readJsonBody(request);
  if (error) return fail(error.status, error.code, error.message, origin);

  const username = auth.user.username;
  const password = String(body.currentPassword ?? body.password ?? '');
  if (!password) {
    return fail(400, 'missing_current_password', '회원 탈퇴를 확인하려면 현재 비밀번호를 입력하세요.', origin);
  }
  if (!(await verifyPassword(password, auth.user))) {
    return fail(400, 'invalid_current_password', '현재 비밀번호가 올바르지 않습니다.', origin);
  }

  // 중간에 관리자 권한이 바뀌었을 수 있으니 저장된 최신 레코드로 판단한다
  const user = (await getUser(env, username)) || auth.user;
  if (user.role === 'admin' && user.active !== false) {
    const admins = await countActiveAdmins(env);
    if (admins <= 1) {
      return fail(400, 'last_admin', '마지막 관리자 계정은 탈퇴할 수 없습니다. 다른 관리자를 먼저 지정한 뒤 탈퇴하세요.', origin);
    }
  }

  // 즉시 파기 — 사용자 레코드가 먼저 사라져야 발급된 토큰도 함께 무효가 된다
  await deleteUser(env, username);
  await clearEmailIndex(env, user.email, username);
  await env.RADAR_KV.delete(RESET_PREFIX + username).catch(() => {});
  await env.RADAR_KV.delete(`rl:forgot:user:${username}`).catch(() => {});
  // 로그인 실패 기록에는 시도한 IP가 남는다 — 같은 아이디 키를 모두 지운다
  try {
    const page = await env.RADAR_KV.list({ prefix: `rl:login:${username}:`, limit: 100 });
    for (const k of page.keys) await env.RADAR_KV.delete(k.name).catch(() => {});
  } catch { /* 목록 조회 실패는 탈퇴를 막지 않는다 */ }

  return json({ ok: true, deleted: username, purgedAt: nowIso() }, 200, origin);
}

async function handleNotices(request, env, origin, auth) {  const raw = await env.RADAR_KV.get(PAYLOAD_KEY);
  if (!raw) {
    return json({
      ok: true,
      meta: {},
      notices: [],
      courses: [],
      uploadedAt: null,
      empty: true,
      message: '아직 업로드된 공고 데이터가 없습니다.',
    }, 200, origin);
  }
  // stored payload is returned as-is (meta / notices / courses)
  const headers = corsHeaders(origin);
  headers.set('Content-Type', 'application/json; charset=utf-8');
  headers.set('Cache-Control', 'no-store');
  return new Response(raw, { status: 200, headers });
}

async function handleAdminListUsers(request, env, origin) {
  const users = await listUsers(env);
  return json({ ok: true, users: users.map(publicUser), count: users.length }, 200, origin);
}

async function handleAdminCreateUser(request, env, origin, auth) {
  const { body, error } = await readJsonBody(request);
  if (error) return fail(error.status, error.code, error.message, origin);

  const u = validateUsername(body.username);
  if (u.error) return fail(400, 'invalid_username', u.error, origin);
  const d = validateDisplayName(body.displayName, u.value);
  if (d.error) return fail(400, 'invalid_display_name', d.error, origin);
  const e = validateEmail(body.email);
  if (e.error) return fail(400, 'invalid_email', e.error, origin);
  const p = validatePassword(body.password ?? body.initialPassword);
  if (p.error) return fail(400, 'weak_password', p.error, origin);
  const r = validateRole(body.role, 'user');
  if (r.error) return fail(400, 'invalid_role', r.error, origin);

  if (await getUser(env, u.value)) {
    return fail(409, 'user_exists', `이미 '${u.value}' 아이디가 있습니다.`, origin);
  }
  if (e.value) {
    const owner = await getEmailOwner(env, e.value);
    if (owner && await getUser(env, owner)) {
      return fail(409, 'email_exists', `이미 '${e.value}' 이메일로 등록된 계정이 있습니다.`, origin);
    }
  }

  const rec = await makePasswordRecord(p.value, env);
  const ts = nowIso();
  const user = {
    username: u.value,
    displayName: d.value,
    role: r.value,
    active: body.active === false ? false : true,
    ...rec,
    tokenVersion: 1,
    mustChangePassword: body.mustChangePassword !== false,
    createdAt: ts,
    updatedAt: ts,
    createdBy: auth.user.username,
  };
  if (e.value) user.email = e.value;
  await putUser(env, user);
  if (e.value) await setEmailIndex(env, e.value, u.value);
  return json({ ok: true, user: publicUser(user) }, 201, origin);
}

async function handleAdminPatchUser(request, env, origin, auth, targetRaw) {
  const username = decodeURIComponent(targetRaw);
  const user = await getUser(env, username);
  if (!user) return fail(404, 'user_not_found', `'${username}' 사용자가 없습니다.`, origin);

  const { body, error } = await readJsonBody(request);
  if (error) return fail(error.status, error.code, error.message, origin);

  const isSelf = username === auth.user.username;
  const next = { ...user };
  const prevEmail = normalizeEmail(user.email);
  const changes = [];

  if (body.displayName !== undefined) {
    const d = validateDisplayName(body.displayName, user.username);
    if (d.error) return fail(400, 'invalid_display_name', d.error, origin);
    next.displayName = d.value;
    changes.push('displayName');
  }

  // 이메일 수정·등록·삭제(빈 값). 관리자는 현재 비밀번호 확인 없이 고칠 수 있다.
  let nextEmail = prevEmail;
  let emailChanged = false;
  if (body.email !== undefined) {
    const e = validateEmail(body.email);
    if (e.error) return fail(400, 'invalid_email', e.error, origin);
    nextEmail = e.value || '';
    if (nextEmail !== prevEmail) {
      if (nextEmail) {
        const owner = await getEmailOwner(env, nextEmail);
        if (owner && owner !== username) {
          return fail(409, 'email_exists', `이미 '${nextEmail}' 이메일로 등록된 계정이 있습니다.`, origin);
        }
      }
      emailChanged = true;
    }
  }

  if (body.role !== undefined) {
    const r = validateRole(body.role, user.role);
    if (r.error) return fail(400, 'invalid_role', r.error, origin);
    if (isSelf && r.value !== 'admin') {
      return fail(400, 'cannot_demote_self', '자기 자신의 관리자 권한은 해제할 수 없습니다.', origin);
    }
    if (user.role === 'admin' && r.value !== 'admin') {
      const admins = await countActiveAdmins(env);
      if (admins <= 1) return fail(400, 'last_admin', '마지막 관리자의 권한은 해제할 수 없습니다.', origin);
    }
    next.role = r.value;
    changes.push('role');
  }

  if (body.active !== undefined) {
    const active = body.active !== false;
    if (isSelf && !active) {
      return fail(400, 'cannot_deactivate_self', '자기 자신은 비활성화할 수 없습니다.', origin);
    }
    if (!active && user.role === 'admin' && user.active !== false) {
      const admins = await countActiveAdmins(env);
      if (admins <= 1) return fail(400, 'last_admin', '마지막 관리자는 비활성화할 수 없습니다.', origin);
    }
    next.active = active;
    changes.push('active');
  }

  if (emailChanged) {
    if (nextEmail) next.email = nextEmail;
    else delete next.email;
    changes.push('email');
  }

  const newPassword = body.password ?? body.newPassword ?? body.initialPassword;
  if (newPassword !== undefined && newPassword !== null && newPassword !== '') {
    const p = validatePassword(newPassword);
    if (p.error) return fail(400, 'weak_password', p.error, origin);
    Object.assign(next, await makePasswordRecord(p.value, env));
    next.mustChangePassword = body.mustChangePassword !== false;
    next.tokenVersion = (user.tokenVersion || 1) + 1;
    next.passwordChangedAt = nowIso();
    changes.push('password');
    if (body.mustChangePassword === false) next.mustChangePassword = false;
  } else if (body.mustChangePassword !== undefined) {
    next.mustChangePassword = body.mustChangePassword !== false;
    changes.push('mustChangePassword');
  }

  if (!changes.length) {
    return fail(400, 'no_changes', '변경할 항목이 없습니다.', origin);
  }

  next.updatedAt = nowIso();
  next.updatedBy = auth.user.username;
  await putUser(env, next);
  if (emailChanged) await syncEmailIndex(env, prevEmail, next);

  const res = { ok: true, user: publicUser(next), changes };
  // 자기 비밀번호를 스스로 바꾼 경우엔 새 토큰을 함께 준다
  if (isSelf && changes.includes('password')) {
    const t = await signToken(next, env);
    res.token = t.token;
    res.expiresAt = t.expiresAt;
  }
  return json(res, 200, origin);
}

async function handleAdminDeleteUser(request, env, origin, auth, targetRaw) {
  const username = decodeURIComponent(targetRaw);
  if (username === auth.user.username) {
    return fail(400, 'cannot_delete_self', '자기 자신은 삭제할 수 없습니다.', origin);
  }
  const user = await getUser(env, username);
  if (!user) return fail(404, 'user_not_found', `'${username}' 사용자가 없습니다.`, origin);

  if (user.role === 'admin' && user.active !== false) {
    const admins = await countActiveAdmins(env);
    if (admins <= 1) return fail(400, 'last_admin', '마지막 관리자는 삭제할 수 없습니다.', origin);
  }
  await deleteUser(env, username);
  if (user.email) await clearEmailIndex(env, user.email, username);
  await env.RADAR_KV.delete(RESET_PREFIX + username).catch(() => {});
  return json({ ok: true, deleted: username }, 200, origin);
}

async function handleAdminUploadNotices(request, env, origin, auth) {
  const { body, error } = await readJsonBody(request);
  if (error) return fail(error.status, error.code, error.message, origin);

  const payload = body.payload && typeof body.payload === 'object' ? body.payload : body;
  const notices = payload.notices;
  if (!Array.isArray(notices)) {
    return fail(400, 'invalid_payload', 'notices 배열이 필요합니다.', origin);
  }
  const courses = Array.isArray(payload.courses) ? payload.courses
    : Array.isArray(payload.educations) ? payload.educations : [];
  const meta = payload.meta && typeof payload.meta === 'object' ? payload.meta : {};

  const record = {
    meta,
    notices,
    courses,
    count: notices.length,
    uploadedAt: nowIso(),
    uploadedBy: auth ? auth.user.username : 'upload-secret',
  };
  const serialized = JSON.stringify(record);
  if (serialized.length > MAX_BODY_BYTES) {
    return fail(413, 'payload_too_large', '데이터가 너무 큽니다(24MB 이내).', origin);
  }
  await env.RADAR_KV.put(PAYLOAD_KEY, serialized);
  await env.RADAR_KV.put(PAYLOAD_INFO_KEY, JSON.stringify({
    uploadedAt: record.uploadedAt,
    uploadedBy: record.uploadedBy,
    count: record.count,
    courses: courses.length,
    collectedAt: meta.collectedAt || null,
  }));

  return json({
    ok: true,
    uploadedAt: record.uploadedAt,
    notices: record.count,
    courses: courses.length,
  }, 200, origin);
}

async function handleBootstrap(request, env, origin) {
  if (!env.BOOTSTRAP_SECRET) {
    return fail(503, 'bootstrap_disabled', 'BOOTSTRAP_SECRET이 설정되지 않아 최초 관리자 생성을 사용할 수 없습니다.', origin);
  }
  const provided = request.headers.get('X-Bootstrap-Secret')
    || (request.headers.get('Authorization') || '').replace(/^Bearer\s+/i, '')
    || '';
  if (!safeEqual(String(provided), String(env.BOOTSTRAP_SECRET))) {
    return fail(403, 'invalid_bootstrap_secret', 'BOOTSTRAP_SECRET이 올바르지 않습니다.', origin);
  }
  const admins = await countActiveAdmins(env);
  if (admins > 0) {
    return fail(409, 'already_bootstrapped', '이미 관리자 계정이 있습니다. 최초 생성은 1회만 가능합니다.', origin);
  }

  const { body, error } = await readJsonBody(request);
  if (error) return fail(error.status, error.code, error.message, origin);

  const u = validateUsername(body.username);
  if (u.error) return fail(400, 'invalid_username', u.error, origin);
  const d = validateDisplayName(body.displayName, u.value);
  if (d.error) return fail(400, 'invalid_display_name', d.error, origin);
  const p = validatePassword(body.password);
  if (p.error) return fail(400, 'weak_password', p.error, origin);

  const existing = await getUser(env, u.value);
  if (existing) return fail(409, 'user_exists', `이미 '${u.value}' 아이디가 있습니다.`, origin);

  const rec = await makePasswordRecord(p.value, env);
  const ts = nowIso();
  const user = {
    username: u.value,
    displayName: d.value,
    role: 'admin',
    active: true,
    ...rec,
    tokenVersion: 1,
    mustChangePassword: false,
    createdAt: ts,
    updatedAt: ts,
    createdBy: 'bootstrap',
  };
  await putUser(env, user);
  return json({ ok: true, user: publicUser(user) }, 201, origin);
}

/* ------------------------------------------------------------------ */
/* 아이디 찾기 · 비밀번호 재설정 (공개)                                  */
/*  - 응답은 계정/이메일 존재 여부를 드러내지 않도록 항상 같은 문구를 준다. */
/* ------------------------------------------------------------------ */

/** POST /api/find-id  { email } */
async function handleFindId(request, env, origin) {
  const { body, error } = await readJsonBody(request);
  if (error) return fail(error.status, error.code, error.message, origin);

  const e = validateEmail(body.email, { required: true });
  if (e.error) return fail(400, 'invalid_email', e.error, origin);

  if (!mailStatus(env).configured) {
    return fail(503, 'mail_unavailable', MAIL_NOT_READY_MESSAGE, origin);
  }

  const ip = clientIp(request);
  const ipLimit = await hitRateLimit(env, `rl:findid:ip:${ip}`, FIND_ID_MAX_PER_IP, FIND_ID_WINDOW_SEC);
  const mailLimit = await hitRateLimit(env, `rl:findid:email:${e.value}`, FIND_ID_MAX_PER_EMAIL, FIND_ID_WINDOW_SEC);
  if (ipLimit.blocked || mailLimit.blocked) {
    return fail(429, 'too_many_requests', '요청이 너무 많습니다. 잠시 후 다시 시도하세요.', origin);
  }

  const user = await findUserByEmail(env, e.value);
  if (user && user.active !== false) {
    await sendMailQuietly(env, mailForFindId(user));
  }
  return json({ ok: true, message: FIND_ID_MESSAGE }, 200, origin);
}

/** POST /api/forgot-password  { username, email } — 6자리 인증코드 발송 */
async function handleForgotPassword(request, env, origin) {
  const { body, error } = await readJsonBody(request);
  if (error) return fail(error.status, error.code, error.message, origin);

  const username = String(body.username || '').trim();
  const e = validateEmail(body.email, { required: true });
  if (!username) return fail(400, 'missing_fields', '아이디와 이메일을 모두 입력하세요.', origin);
  if (e.error) return fail(400, 'invalid_email', e.error, origin);

  if (!mailStatus(env).configured) {
    return fail(503, 'mail_unavailable', MAIL_NOT_READY_MESSAGE, origin);
  }

  const ip = clientIp(request);
  const ipLimit = await hitRateLimit(env, `rl:forgot:ip:${ip}`, FORGOT_MAX_PER_IP, FORGOT_WINDOW_SEC);
  const userLimit = await hitRateLimit(env, `rl:forgot:user:${username.toLowerCase()}`, FORGOT_MAX_PER_USER, FORGOT_WINDOW_SEC);
  if (ipLimit.blocked || userLimit.blocked) {
    return fail(429, 'too_many_requests', '요청이 너무 많습니다. 잠시 후 다시 시도하세요.', origin);
  }

  const user = await getUser(env, username);
  const userEmail = normalizeEmail(user && user.email);
  const matches = !!user && !!userEmail && userEmail === e.value;
  if (matches && user.active !== false) {
    const code = generateResetCode();
    const salt = randomB64(16);
    const hash = await hashResetCode(user.username, salt, code);
    const now = nowSec();
    await env.RADAR_KV.put(RESET_PREFIX + user.username, JSON.stringify({
      v: 1,
      salt,
      hash,
      tries: 0,
      exp: now + RESET_CODE_TTL,
      createdAt: nowIso(),
      email: userEmail,
    }), { expirationTtl: RESET_CODE_TTL });
    await sendMailQuietly(env, mailForResetCode(user, code));
  }
  return json({ ok: true, message: FORGOT_MESSAGE, expiresIn: RESET_CODE_TTL }, 200, origin);
}

/** POST /api/reset-password  { username, code, newPassword } */
async function handleResetPassword(request, env, origin) {
  const { body, error } = await readJsonBody(request);
  if (error) return fail(error.status, error.code, error.message, origin);

  const username = String(body.username || '').trim();
  const code = String(body.code ?? '').trim();
  if (!username || !code) {
    return fail(400, 'missing_fields', '아이디와 인증코드를 입력하세요.', origin);
  }
  const p = validatePassword(body.newPassword ?? body.password);
  if (p.error) return fail(400, 'weak_password', p.error, origin);
  if (!/^\d{6}$/.test(code)) {
    return fail(400, 'invalid_code', '인증코드는 6자리 숫자입니다.', origin);
  }

  const ipLimit = await hitRateLimit(env, `rl:reset:ip:${clientIp(request)}`, RESET_MAX_PER_IP, RESET_WINDOW_SEC);
  if (ipLimit.blocked) {
    return fail(429, 'too_many_requests', '요청이 너무 많습니다. 잠시 후 다시 시도하세요.', origin);
  }

  const invalid = () => fail(400, 'reset_code_invalid',
    '인증코드가 올바르지 않거나 만료되었습니다. 인증코드를 다시 받아 주세요.', origin);
  const key = RESET_PREFIX + username;
  const user = await getUser(env, username);
  if (!user || user.active === false) return invalid();

  const raw = await env.RADAR_KV.get(key);
  if (!raw) return invalid();
  let rec;
  try { rec = JSON.parse(raw); } catch { return invalid(); }

  const now = nowSec();
  if (!rec || !rec.salt || !rec.hash || !rec.exp || rec.exp <= now) {
    await env.RADAR_KV.delete(key).catch(() => {});
    return invalid();
  }
  const tries = parseInt(rec.tries, 10) || 0;
  if (tries >= RESET_MAX_TRIES) {
    await env.RADAR_KV.delete(key).catch(() => {});
    return fail(429, 'too_many_attempts', '인증코드 입력 횟수를 초과했습니다. 인증코드를 다시 받아 주세요.', origin);
  }

  const hash = await hashResetCode(user.username, rec.salt, code);
  if (!safeEqual(hash, String(rec.hash))) {
    const nextTries = tries + 1;
    const left = RESET_MAX_TRIES - nextTries;
    await env.RADAR_KV.put(key, JSON.stringify({ ...rec, tries: nextTries }), {
      expirationTtl: Math.max(60, rec.exp - now),
    });
    // 횟수를 다 쓰면 코드를 지우지 않고 잠금 상태로 남긴다(정답을 넣어도 더는 통과하지 않는다)
    if (left <= 0) {
      return fail(429, 'too_many_attempts',
        '인증코드 입력 횟수를 초과했습니다. 인증코드를 다시 받아 주세요.', origin);
    }
    return fail(400, 'invalid_code',
      `인증코드가 올바르지 않습니다. ${left}회 더 시도할 수 있습니다.`, origin);
  }

  // 성공: 새 비밀번호 저장 → 기존 세션(tokenVersion) 무효화 → 인증코드 삭제
  const password = await makePasswordRecord(p.value, env);
  const updated = {
    ...user,
    ...password,
    mustChangePassword: false,
    tokenVersion: (user.tokenVersion || 1) + 1,
    passwordChangedAt: nowIso(),
    updatedAt: nowIso(),
  };
  await putUser(env, updated);
  await env.RADAR_KV.delete(key).catch(() => {});
  return json({ ok: true, message: '비밀번호를 재설정했습니다. 새 비밀번호로 로그인하세요.' }, 200, origin);
}

/** GET /api/_mail/outbox?to=&limit=&clear=1 — MAIL_TEST_MODE(비운영)에서만 열린다 */
async function handleTestOutbox(env, origin, url) {
  if (!mailTestAllowed(env)) return fail(404, 'not_found', '없는 API 경로입니다.', origin);
  const to = normalizeEmail(url.searchParams.get('to') || '');
  const limit = Math.min(50, Math.max(1, parseInt(url.searchParams.get('limit') || '20', 10) || 20));
  const page = await env.RADAR_KV.list({ prefix: MAIL_OUTBOX_PREFIX, limit: 1000 });
  const mails = [];
  for (const k of page.keys) {
    const raw = await env.RADAR_KV.get(k.name);
    if (!raw) continue;
    let rec;
    try { rec = JSON.parse(raw); } catch { continue; }
    if (to && normalizeEmail(rec.to) !== to) continue;
    mails.push(rec);
  }
  mails.sort((a, b) => String(b.id).localeCompare(String(a.id)));
  if (url.searchParams.get('clear') === '1') {
    for (const k of page.keys) await env.RADAR_KV.delete(k.name).catch(() => {});
  }
  return json({ ok: true, count: mails.length, mails: mails.slice(0, limit) }, 200, origin);
}

/* ------------------------------------------------------------------ */
/* 엔트리                                                              */
/* ------------------------------------------------------------------ */

export default {
  async fetch(request, env) {
    RUNTIME_ENV = env;
    const origin = request.headers.get('Origin') || '';
    const url = new URL(request.url);
    const path = url.pathname.replace(/\/+$/, '') || '/';
    const method = request.method.toUpperCase();

    // CORS preflight
    if (method === 'OPTIONS') {
      const headers = corsHeaders(origin);
      headers.set('Content-Length', '0');
      return new Response(null, { status: 204, headers });
    }

    // 허용되지 않은 오리진에서 온 브라우저 요청은 CORS 헤더가 없어 브라우저가 막지만,
    // 서버 쪽에서도 명시적으로 막아 둔다(직접 호출 방지).
    if (origin && !isAllowedOrigin(origin, env)) {
      return fail(403, 'origin_not_allowed', '허용되지 않은 출처입니다.', origin);
    }

    try {
      if (!env.RADAR_KV) {
        return fail(500, 'kv_not_configured', 'KV(RADAR_KV) 바인딩이 없습니다.', origin);
      }

      /* ---------------- 공개 ---------------- */
      if (path === '/api/health' && method === 'GET') {
        return await handleHealth(request, env, origin);
      }

      if (path === '/api/login' && method === 'POST') {
        return await handleLogin(request, env, origin);
      }

      // 셀프 회원가입 (공개) — IP 기준 횟수 제한은 handleRegister 안에서 처리
      if (path === '/api/register' && method === 'POST') {
        return await handleRegister(request, env, origin);
      }

      // 아이디 찾기 · 비밀번호 재설정 (공개, 메일 발송)
      if (path === '/api/find-id' && method === 'POST') {
        return await handleFindId(request, env, origin);
      }

      if (path === '/api/forgot-password' && method === 'POST') {
        return await handleForgotPassword(request, env, origin);
      }

      if (path === '/api/reset-password' && method === 'POST') {
        return await handleResetPassword(request, env, origin);
      }

      // 로컬 테스트용 메일 아웃박스 (MAIL_TEST_MODE + 비운영에서만)
      if (path === '/api/_mail/outbox' && method === 'GET') {
        return await handleTestOutbox(env, origin, url);
      }

      if (path === '/api/bootstrap' && method === 'POST') {
        return await handleBootstrap(request, env, origin);
      }

      // 수집기 업로드: UPLOAD_SECRET 헤더 또는 관리자 토큰
      if (path === '/api/admin/notices' && method === 'POST') {
        const uploadSecret = request.headers.get('X-Upload-Secret') || '';
        const secretOk = env.UPLOAD_SECRET && safeEqual(String(uploadSecret), String(env.UPLOAD_SECRET));
        let auth = null;
        if (!secretOk) {
          auth = await authenticate(request, env);
          if (auth.error) return authErrorResponse(auth.error, origin);
          if (auth.user.role !== 'admin') {
            return fail(403, 'forbidden', '관리자만 공고를 업로드할 수 있습니다.', origin);
          }
        }
        return await handleAdminUploadNotices(request, env, origin, auth);
      }

      if (path === '/' || path === '/api') {
        return json({
          ok: true,
          service: 'kmtca-radar-api',
          endpoints: ['/api/health', '/api/login', '/api/register', '/api/me', '/api/me/password', '/api/me/delete', '/api/notices',
            '/api/find-id', '/api/forgot-password', '/api/reset-password',
            '/api/admin/users', '/api/admin/users/:username', '/api/admin/notices', '/api/bootstrap'],
        }, 200, origin);
      }

      /* ---------------- 인증 필요 ---------------- */
      if (path.startsWith('/api/')) {
        const auth = await authenticate(request, env);
        if (auth.error) return authErrorResponse(auth.error, origin);

        if (path === '/api/me' && method === 'GET') {
          return await handleMe(request, env, origin, auth);
        }

        // 내 정보(이름)·비밀번호 수정 — PATCH /api/me 또는 POST /api/me/profile
        if ((path === '/api/me' && method === 'PATCH') || (path === '/api/me/profile' && method === 'POST')) {
          return await handleUpdateMe(request, env, origin, auth);
        }

        if (path === '/api/me/password' && method === 'POST') {
          return await handleChangePassword(request, env, origin, auth);
        }

        // 본인 회원 탈퇴(개인정보 즉시 파기) — DELETE /api/me 또는 POST /api/me/delete
        if ((path === '/api/me' && method === 'DELETE') || (path === '/api/me/delete' && method === 'POST')) {
          return await handleDeleteMe(request, env, origin, auth);
        }

        if (path === '/api/notices' && method === 'GET') {
          return await handleNotices(request, env, origin, auth);
        }

        if (path === '/api/admin/users' && method === 'GET') {
          if (auth.user.role !== 'admin') return fail(403, 'forbidden', '관리자만 접근할 수 있습니다.', origin);
          return await handleAdminListUsers(request, env, origin, auth);
        }

        if (path === '/api/admin/users' && method === 'POST') {
          if (auth.user.role !== 'admin') return fail(403, 'forbidden', '관리자만 접근할 수 있습니다.', origin);
          return await handleAdminCreateUser(request, env, origin, auth);
        }

        const userMatch = /^\/api\/admin\/users\/([^/]+)$/.exec(path);
        if (userMatch) {
          if (auth.user.role !== 'admin') return fail(403, 'forbidden', '관리자만 접근할 수 있습니다.', origin);
          if (method === 'PATCH') {
            return await handleAdminPatchUser(request, env, origin, auth, userMatch[1]);
          }
          if (method === 'DELETE') {
            return await handleAdminDeleteUser(request, env, origin, auth, userMatch[1]);
          }
          return fail(405, 'method_not_allowed', '지원하지 않는 메서드입니다.', origin);
        }

        return fail(404, 'not_found', '없는 API 경로입니다.', origin);
      }

      return fail(404, 'not_found', '없는 경로입니다.', origin);
    } catch (err) {
      return fail(500, 'internal_error', `서버 오류: ${err && err.message ? err.message : err}`, origin);
    }
  },
};
