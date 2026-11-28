/**
 * 로컬(인프로세스) 테스트 — Node 18+ 에서 실행: node test/run.mjs
 *
 * 실제 Worker 모듈(src/index.js)을 그대로 불러와, KV만 메모리 구현으로 바꿔
 * 전체 API 흐름을 검증한다. (WebCrypto·Request·Response·Headers는 Node 내장 사용)
 */
import worker from '../src/index.js';
import { runSuite } from './suite.mjs';

class MemoryKV {
  constructor() { this.map = new Map(); }
  async get(key) { return this.map.has(key) ? this.map.get(key) : null; }
  async put(key, value, _opts) { this.map.set(key, String(value)); }
  async delete(key) { this.map.delete(key); }
  async list({ prefix = '', cursor, limit = 1000 } = {}) {
    const names = [...this.map.keys()].filter(k => k.startsWith(prefix)).sort();
    const start = cursor ? Number(cursor) : 0;
    const slice = names.slice(start, start + limit);
    const next = start + slice.length;
    const complete = next >= names.length;
    return {
      keys: slice.map(name => ({ name })),
      list_complete: complete,
      cursor: complete ? undefined : String(next),
    };
  }
}

const env = {
  RADAR_KV: new MemoryKV(),
  TOKEN_SECRET: 'local-test-token-secret-please-change',
  BOOTSTRAP_SECRET: 'test-bootstrap-secret',
  UPLOAD_SECRET: 'test-upload-secret',
  ENVIRONMENT: 'local-test',
  SESSION_TTL: '604800',
  // 실제 메일을 보내지 않고 KV 아웃박스에 남겨 테스트가 인증코드를 읽는다
  MAIL_TEST_MODE: 'true',
};

/** 테스트 아웃박스에서 최근 메일을 읽는다(최신순) */
async function readMail(to) {
  const want = to ? String(to).toLowerCase() : '';
  const out = [];
  for (const [k, v] of env.RADAR_KV.map.entries()) {
    if (!k.startsWith('mail:outbox:')) continue;
    let rec;
    try { rec = JSON.parse(v); } catch { continue; }
    if (want && String(rec.to || '').toLowerCase() !== want) continue;
    out.push(rec);
  }
  out.sort((a, b) => String(b.id).localeCompare(String(a.id)));
  return out;
}

async function call(method, path, { token, body, headers = {}, origin } = {}) {
  const h = new Headers(headers);
  if (token) h.set('Authorization', `Bearer ${token}`);
  if (origin) h.set('Origin', origin);
  if (body !== undefined) h.set('Content-Type', 'application/json');
  const init = { method, headers: h };
  if (body !== undefined) init.body = JSON.stringify(body);
  const req = new Request(`https://api.kmtca-radar.test${path}`, init);
  const res = await worker.fetch(req, env);
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = text; }
  return { status: res.status, headers: res.headers, data };
}

const { failures } = await runSuite(call, {
  uploadSecret: env.UPLOAD_SECRET,
  bootstrapSecret: env.BOOTSTRAP_SECRET,
  mailTest: true,
  readMail,
});

/* ---------- 반복 횟수 설정(PBKDF2_ITERATIONS) 동작 확인 ----------
   무료 플랜(요청당 10ms CPU)에서 100,000회가 무거울 때 낮춰 쓸 수 있고,
   설정을 바꿔도 기존 사용자(저장된 iterations)는 그대로 로그인돼야 한다. */
let extraFail = 0;
const ok = (name, cond, detail = '') => {
  if (!cond) extraFail++;
  console.log(`${cond ? '✔' : '✘'} ${name}${cond || !detail ? '' : '  →  ' + detail}`);
};

{
  const kv = new MemoryKV();
  const low = { RADAR_KV: kv, TOKEN_SECRET: 'low-secret', BOOTSTRAP_SECRET: 'b', UPLOAD_SECRET: 'u', PBKDF2_ITERATIONS: '5000' };
  const callLow = async (method, path, { token, body, headers = {} } = {}) => {
    const h = new Headers(headers);
    if (token) h.set('Authorization', `Bearer ${token}`);
    if (body !== undefined) h.set('Content-Type', 'application/json');
    const res = await worker.fetch(new Request('https://api.test' + path, {
      method, headers: h, body: body !== undefined ? JSON.stringify(body) : undefined,
    }), low);
    return { status: res.status, data: await res.json().catch(() => null) };
  };

  const health = await callLow('GET', '/api/health');
  ok('PBKDF2_ITERATIONS=5000 반영', health.data.passwordHashing.iterations === 5000, JSON.stringify(health.data.passwordHashing));

  const boot = await callLow('POST', '/api/bootstrap', {
    headers: { 'X-Bootstrap-Secret': 'b' },
    body: { username: 'lowuser', displayName: '저반복', password: 'low-pass-1234' },
  });
  ok('저반복 설정으로 관리자 생성', boot.status === 201, JSON.stringify(boot.data));

  const stored = JSON.parse(await kv.get('user:lowuser'));
  ok('저장된 반복 횟수 = 5000', stored.iterations === 5000, String(stored.iterations));

  low.PBKDF2_ITERATIONS = '100000';   // 나중에 설정을 올려도
  const relogin = await callLow('POST', '/api/login', {
    body: { username: 'lowuser', password: 'low-pass-1234' },
  });
  ok('설정 변경 후 기존 계정 로그인 유지', relogin.status === 200, `status=${relogin.status}`);
}

const totalFail = failures + extraFail;
process.exit(totalFail ? 1 : 0);
