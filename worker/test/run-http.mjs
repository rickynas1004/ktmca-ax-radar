/**
 * 실제 Workers 런타임 테스트 — `wrangler dev`(workerd + Miniflare KV)를 띄워 HTTP로 검증
 * 실행: node test/run-http.mjs   (worker 디렉터리에서)
 */
import { spawn } from 'node:child_process';
import { rm } from 'node:fs/promises';
import { setTimeout as sleep } from 'node:timers/promises';
import { runSuite } from './suite.mjs';

const PORT = Number(process.env.PORT || 8788);
const BASE = `http://127.0.0.1:${PORT}`;
const STATE_DIR = 'test/.state';

await rm(STATE_DIR, { recursive: true, force: true });

const child = spawn(
  process.execPath,
  ['node_modules/wrangler/bin/wrangler.js', 'dev', '--port', String(PORT), '--ip', '127.0.0.1',
    '--persist-to', STATE_DIR, '--log-level', 'warn'],
  { stdio: ['ignore', 'pipe', 'pipe'], detached: true, env: { ...process.env, CI: '1', NO_COLOR: '1' } },
);

let log = '';
child.stdout.on('data', d => { log += d.toString(); });
child.stderr.on('data', d => { log += d.toString(); });

const shutdown = () => {
  try { process.kill(-child.pid, 'SIGTERM'); } catch { /* already gone */ }
};
process.on('exit', shutdown);

async function waitForServer(timeoutMs = 90000) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    try {
      const res = await fetch(`${BASE}/api/health`);
      if (res.ok) return true;
    } catch { /* not up yet */ }
    await sleep(500);
  }
  return false;
}

let ready = false;
try {
  ready = await waitForServer();
  if (!ready) {
    console.error('wrangler dev 기동 실패\n' + log.slice(-4000));
    process.exit(1);
  }
  console.log(`wrangler dev 기동 완료 → ${BASE}\n`);

  async function call(method, path, { token, body, headers = {}, origin } = {}) {
    const h = new Headers(headers);
    if (token) h.set('Authorization', `Bearer ${token}`);
    if (origin) h.set('Origin', origin);
    if (body !== undefined) h.set('Content-Type', 'application/json');
    const res = await fetch(BASE + path, {
      method,
      headers: h,
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
    const text = await res.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = text; }
    return { status: res.status, headers: res.headers, data };
  }

  // `wrangler dev` 는 .dev.vars 의 MAIL_TEST_MODE 를 읽는다(운영 설정에서는 503 → 실패로 드러남)
  async function readMail(to) {
    const qs = new URLSearchParams({ limit: '50' });
    if (to) qs.set('to', to);
    const res = await fetch(`${BASE}/api/_mail/outbox?${qs}`);
    if (!res.ok) return [];
    const data = await res.json().catch(() => null);
    return (data && data.mails) || [];
  }

  const { failures } = await runSuite(call, {
    uploadSecret: process.env.UPLOAD_SECRET || 'test-upload-secret',
    bootstrapSecret: process.env.BOOTSTRAP_SECRET || 'test-bootstrap-secret',
    mailTest: true,
    readMail,
  });
  shutdown();
  process.exit(failures ? 1 : 0);
} catch (err) {
  console.error('테스트 실행 중 오류:', err);
  console.error(log.slice(-4000));
  shutdown();
  process.exit(1);
}
