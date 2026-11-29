/**
 * 레이다 API 통합 테스트 시나리오 (in-process / HTTP 공용)
 *
 * call(method, path, {token, body, headers, origin}) → { status, headers, data }
 */
export async function runSuite(call, opts = {}) {
  const results = [];
  const state = {};
  let failures = 0;

  const ok = (name, cond, detail) => {
    results.push({ name, pass: !!cond, detail });
    if (!cond) failures++;
    const mark = cond ? '✔' : '✘';
    console.log(`${mark} ${name}${cond || !detail ? '' : '  →  ' + detail}`);
  };

  const eq = (name, actual, expected) => {
    const pass = JSON.stringify(actual) === JSON.stringify(expected);
    ok(name, pass, `expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
  };

  const status = (name, res, expected) => {
    ok(`${name} [${res.status}]`, res.status === expected, `expected ${expected}, got ${res.status} ${JSON.stringify(res.data)}`);
  };

  const bearer = (token) => ({ Authorization: `Bearer ${token}` });
  const uploadSecret = opts.uploadSecret || 'test-upload-secret';
  const bootstrapSecret = opts.bootstrapSecret || 'test-bootstrap-secret';

  /* ---------- 1. health ---------- */
  {
    const res = await call('GET', '/api/health');
    status('health: 200', res, 200);
    eq('health: ok=true', res.data.ok, true);
  }

  /* ---------- 2. bootstrap ---------- */
  {
    status('bootstrap: 시크릿 없음 → 403', await call('POST', '/api/bootstrap', {
      body: { username: 'boss', displayName: '관리자', password: 'boss-pass-1234' },
    }), 403);

    status('bootstrap: 잘못된 시크릿 → 403', await call('POST', '/api/bootstrap', {
      headers: { 'X-Bootstrap-Secret': 'nope' },
      body: { username: 'boss', displayName: '관리자', password: 'boss-pass-1234' },
    }), 403);

    const created = await call('POST', '/api/bootstrap', {
      headers: { 'X-Bootstrap-Secret': bootstrapSecret },
      body: { username: 'boss', displayName: '나종철', password: 'boss-pass-1234' },
    });
    status('bootstrap: 최초 관리자 생성 → 201', created, 201);
    eq('bootstrap: role=admin', created.data.user.role, 'admin');
    ok('bootstrap: 응답에 해시·솔트 없음',
      !('hash' in created.data.user) && !('salt' in created.data.user),
      JSON.stringify(Object.keys(created.data.user || {})));

    status('bootstrap: 두 번째 시도 → 409 차단', await call('POST', '/api/bootstrap', {
      headers: { 'X-Bootstrap-Secret': bootstrapSecret },
      body: { username: 'boss2', password: 'boss2-pass-1234' },
    }), 409);

    status('bootstrap: 짧은 비번 → 400 (차단 확인용은 관리자 존재 후 409가 먼저)', await call('POST', '/api/bootstrap', {
      headers: { 'X-Bootstrap-Secret': bootstrapSecret },
      body: { username: 'boss3', password: 'short' },
    }), 409);
  }

  /* ---------- 3. 로그인 ---------- */
  {
    status('login: 잘못된 비밀번호 → 401', await call('POST', '/api/login', {
      body: { username: 'boss', password: 'wrong-password' },
    }), 401);

    const noUser = await call('POST', '/api/login', {
      body: { username: 'no-such-user', password: 'whatever-1234' },
    });
    status('login: 없는 아이디 → 401', noUser, 401);
    eq('login: 실패 시 토큰 없음', noUser.data.token, undefined);

    const login = await call('POST', '/api/login', {
      body: { username: 'boss', password: 'boss-pass-1234' },
    });
    status('login: 정상 → 200', login, 200);
    ok('login: 토큰 발급', typeof login.data.token === 'string' && login.data.token.includes('.'));
    eq('login: user 페이로드', login.data.user, {
      ...login.data.user,
      username: 'boss',
      displayName: '나종철',
      role: 'admin',
      active: true,
    });
    state.adminToken = login.data.token;

    const empty = await call('POST', '/api/login', { body: {} });
    status('login: 아이디/비번 누락 → 400', empty, 400);
  }

  /* ---------- 4. 로그인 실패 제한 ---------- */
  {
    let last;
    for (let i = 1; i <= 10; i++) {
      last = await call('POST', '/api/login', { body: { username: 'throttle-target', password: 'bad-pass-0000' } });
    }
    ok('login: 10회 실패까지는 401', last.status === 401, `got ${last.status}`);
    const blocked = await call('POST', '/api/login', { body: { username: 'throttle-target', password: 'bad-pass-0000' } });
    status('login: 11번째 시도 → 429 차단', blocked, 429);
  }

  /* ---------- 5. 인증 게이트 ---------- */
  {
    status('notices: 토큰 없음 → 401', await call('GET', '/api/notices'), 401);
    status('notices: 위조 토큰 → 401', await call('GET', '/api/notices', {
      headers: bearer('abc.def'),
    }), 401);

    const tampered = state.adminToken.slice(0, -1) + (state.adminToken.endsWith('A') ? 'B' : 'A');
    status('notices: 서명 변조 토큰 → 401', await call('GET', '/api/notices', { headers: bearer(tampered) }), 401);

    const me = await call('GET', '/api/me', { headers: bearer(state.adminToken) });
    status('me: 정상 토큰 → 200', me, 200);
    eq('me: username', me.data.user.username, 'boss');
    ok('me: 세션 만료 정보', typeof me.data.session.exp === 'number' && me.data.session.exp > me.data.session.iat);
  }

  /* ---------- 6. 관리자 사용자 관리 ---------- */
  {
    status('admin/users: 비인증 → 401', await call('GET', '/api/admin/users'), 401);

    const list = await call('GET', '/api/admin/users', { headers: bearer(state.adminToken) });
    status('admin/users: 목록 → 200', list, 200);
    eq('admin/users: 1명', list.data.count, 1);
    ok('admin/users: 해시·솔트 미노출',
      list.data.users.every(u => !('hash' in u) && !('salt' in u)),
      JSON.stringify(list.data.users[0]));

    status('admin/users: 짧은 초기비번 → 400', await call('POST', '/api/admin/users', {
      headers: bearer(state.adminToken),
      body: { username: 'kim', displayName: '김지인', password: 'short', role: 'user' },
    }), 400);

    status('admin/users: 잘못된 아이디(한글) → 400', await call('POST', '/api/admin/users', {
      headers: bearer(state.adminToken),
      body: { username: '김지인', displayName: '김지인', password: 'kim-pass-1234' },
    }), 400);

    const created = await call('POST', '/api/admin/users', {
      headers: bearer(state.adminToken),
      body: { username: 'kim', displayName: '김지인', password: 'kim-pass-1234', role: 'user' },
    });
    status('admin/users: 사용자 추가 → 201', created, 201);
    eq('admin/users: 추가된 사용자 role', created.data.user.role, 'user');

    status('admin/users: 중복 아이디 → 409', await call('POST', '/api/admin/users', {
      headers: bearer(state.adminToken),
      body: { username: 'kim', displayName: '김지인2', password: 'kim-pass-5678' },
    }), 409);

    const kimLogin = await call('POST', '/api/login', {
      body: { username: 'kim', password: 'kim-pass-1234' },
    });
    status('kim 로그인 → 200', kimLogin, 200);
    state.kimToken = kimLogin.data.token;

    status('kim: 관리자 목록 접근 → 403', await call('GET', '/api/admin/users', {
      headers: bearer(state.kimToken),
    }), 403);
    status('kim: 공고 조회는 가능 → 200 (데이터 없음)', await call('GET', '/api/notices', {
      headers: bearer(state.kimToken),
    }), 200);

    // 이름·권한 수정
    const patched = await call('PATCH', '/api/admin/users/kim', {
      headers: bearer(state.adminToken),
      body: { displayName: '김지인 팀장', role: 'admin' },
    });
    status('admin/users: 이름·권한 수정 → 200', patched, 200);
    eq('admin/users: 이름 반영', patched.data.user.displayName, '김지인 팀장');
    eq('admin/users: 권한 반영', patched.data.user.role, 'admin');

    // 권한을 올리면 기존 토큰으로도 관리자 기능 사용 가능(권한은 토큰이 아니라 저장소 기준)
    status('kim: 권한 상승 후 관리자 목록 → 200', await call('GET', '/api/admin/users', {
      headers: bearer(state.kimToken),
    }), 200);

    await call('PATCH', '/api/admin/users/kim', {
      headers: bearer(state.adminToken),
      body: { role: 'user' },
    });

    // 관리자 비밀번호 초기화 → 기존 세션 무효화
    const reset = await call('PATCH', '/api/admin/users/kim', {
      headers: bearer(state.adminToken),
      body: { password: 'kim-reset-9999' },
    });
    status('admin/users: 비밀번호 초기화 → 200', reset, 200);
    ok('admin/users: 초기화 시 mustChangePassword', reset.data.user.mustChangePassword === true);
    status('kim: 초기화 후 기존 토큰 → 401', await call('GET', '/api/me', {
      headers: bearer(state.kimToken),
    }), 401);
    status('kim: 옛 비밀번호 로그인 → 401', await call('POST', '/api/login', {
      body: { username: 'kim', password: 'kim-pass-1234' },
    }), 401);
    const kimRe = await call('POST', '/api/login', {
      body: { username: 'kim', password: 'kim-reset-9999' },
    });
    status('kim: 새 비밀번호 로그인 → 200', kimRe, 200);
    state.kimToken = kimRe.data.token;
  }

  /* ---------- 7. 본인 비밀번호 변경 ---------- */
  {
    status('me/password: 현재 비번 틀림 → 400', await call('POST', '/api/me/password', {
      headers: bearer(state.adminToken),
      body: { currentPassword: 'wrong-current', newPassword: 'new-boss-1234' },
    }), 400);

    status('me/password: 짧은 새 비번 → 400', await call('POST', '/api/me/password', {
      headers: bearer(state.adminToken),
      body: { currentPassword: 'boss-pass-1234', newPassword: 'short' },
    }), 400);

    status('me/password: 이전과 같은 비번 → 400', await call('POST', '/api/me/password', {
      headers: bearer(state.adminToken),
      body: { currentPassword: 'boss-pass-1234', newPassword: 'boss-pass-1234' },
    }), 400);

    const changed = await call('POST', '/api/me/password', {
      headers: bearer(state.adminToken),
      body: { currentPassword: 'boss-pass-1234', newPassword: 'new-boss-1234' },
    });
    status('me/password: 변경 성공 → 200', changed, 200);
    ok('me/password: 새 토큰 반환', typeof changed.data.token === 'string');

    status('me/password: 이전 토큰 무효 → 401', await call('GET', '/api/me', {
      headers: bearer(state.adminToken),
    }), 401);
    status('me/password: 새 토큰 유효 → 200', await call('GET', '/api/me', {
      headers: bearer(changed.data.token),
    }), 200);
    status('login: 옛 비번 → 401', await call('POST', '/api/login', {
      body: { username: 'boss', password: 'boss-pass-1234' },
    }), 401);
    const relogin = await call('POST', '/api/login', {
      body: { username: 'boss', password: 'new-boss-1234' },
    });
    status('login: 새 비번 → 200', relogin, 200);
    state.adminToken = relogin.data.token;
  }

  /* ---------- 8. 활성/비활성 ---------- */
  {
    const created = await call('POST', '/api/admin/users', {
      headers: bearer(state.adminToken),
      body: { username: 'lee', displayName: '이수습', password: 'lee-pass-1234', role: 'user' },
    });
    status('admin/users: lee 추가 → 201', created, 201);

    const leeLogin = await call('POST', '/api/login', {
      body: { username: 'lee', password: 'lee-pass-1234' },
    });
    state.leeToken = leeLogin.data.token;

    status('admin/users: lee 비활성화 → 200', await call('PATCH', '/api/admin/users/lee', {
      headers: bearer(state.adminToken),
      body: { active: false },
    }), 200);

    status('lee: 비활성 후 기존 토큰 → 403', await call('GET', '/api/notices', {
      headers: bearer(state.leeToken),
    }), 403);
    status('lee: 비활성 후 로그인 → 403', await call('POST', '/api/login', {
      body: { username: 'lee', password: 'lee-pass-1234' },
    }), 403);

    status('admin/users: lee 재활성화 → 200', await call('PATCH', '/api/admin/users/lee', {
      headers: bearer(state.adminToken),
      body: { active: true },
    }), 200);
    status('lee: 재활성 후 로그인 → 200', await call('POST', '/api/login', {
      body: { username: 'lee', password: 'lee-pass-1234' },
    }), 200);
  }

  /* ---------- 9. 자기 보호 ---------- */
  {
    status('admin/users: 자기 자신 삭제 → 400', await call('DELETE', '/api/admin/users/boss', {
      headers: bearer(state.adminToken),
    }), 400);
    status('admin/users: 자기 권한 해제 → 400', await call('PATCH', '/api/admin/users/boss', {
      headers: bearer(state.adminToken),
      body: { role: 'user' },
    }), 400);
    status('admin/users: 자기 비활성화 → 400', await call('PATCH', '/api/admin/users/boss', {
      headers: bearer(state.adminToken),
      body: { active: false },
    }), 400);
    status('admin/users: 없는 사용자 삭제 → 404', await call('DELETE', '/api/admin/users/ghost', {
      headers: bearer(state.adminToken),
    }), 404);
    status('admin/users: 없는 사용자 수정 → 404', await call('PATCH', '/api/admin/users/ghost', {
      headers: bearer(state.adminToken),
      body: { displayName: '유령' },
    }), 404);
    status('admin/users: 삭제 → 200', await call('DELETE', '/api/admin/users/lee', {
      headers: bearer(state.adminToken),
    }), 200);
    status('삭제된 사용자 로그인 → 401', await call('POST', '/api/login', {
      body: { username: 'lee', password: 'lee-pass-1234' },
    }), 401);
  }

  /* ---------- 10. 공고 업로드 ---------- */
  {
    const payload = {
      meta: { collectedAt: '2026-11-28T11:28:33+09:00', today: '2026-11-28', stats: { total: 2 } },
      notices: [
        { id: 'test:1', title: '테스트 공고 1', applyEnd: '2026-12-31', nature: ['전문가모집'] },
        { id: 'test:2', title: '테스트 공고 2', applyEnd: '2026-12-15', nature: ['기업지원'] },
      ],
      courses: [{ id: 'edu:1', title: '테스트 교육', isCourse: true }],
    };

    status('upload: 시크릿 없음 → 401', await call('POST', '/api/admin/notices', { body: payload }), 401);
    status('upload: 잘못된 시크릿 → 401', await call('POST', '/api/admin/notices', {
      headers: { 'X-Upload-Secret': 'wrong-secret' },
      body: payload,
    }), 401);

    const up = await call('POST', '/api/admin/notices', {
      headers: { 'X-Upload-Secret': uploadSecret },
      body: payload,
    });
    status('upload: 올바른 시크릿 → 200', up, 200);
    eq('upload: 건수', up.data.notices, 2);

    const got = await call('GET', '/api/notices', { headers: bearer(state.adminToken) });
    status('notices: 인증 후 조회 → 200', got, 200);
    eq('notices: meta 유지', got.data.meta.today, '2026-11-28');
    eq('notices: notices 2건', got.data.notices.length, 2);
    eq('notices: courses 1건', got.data.courses.length, 1);
    ok('notices: uploadedAt 기록', typeof got.data.uploadedAt === 'string');
    ok('notices: 비인증 응답과 분리', (await call('GET', '/api/notices')).status === 401);

    // 잘못된 본문
    status('upload: notices 없음 → 400', await call('POST', '/api/admin/notices', {
      headers: { 'X-Upload-Secret': uploadSecret },
      body: { meta: {} },
    }), 400);

    // 관리자 토큰으로도 업로드 가능
    status('upload: 관리자 토큰으로도 → 200', await call('POST', '/api/admin/notices', {
      headers: bearer(state.adminToken),
      body: payload,
    }), 200);

    const health = await call('GET', '/api/health');
    eq('health: 업로드 후 공고 수', health.data.data.notices, 2);
  }

  /* ---------- 11. CORS ---------- */
  {
    const preflight = await call('OPTIONS', '/api/login', {
      origin: 'https://rickynas1004.github.io',
    });
    status('cors: GitHub Pages preflight → 204', preflight, 204);
    eq('cors: 허용 오리진 반영', preflight.headers.get('access-control-allow-origin'), 'https://rickynas1004.github.io');
    ok('cors: 허용 메서드', /PATCH/.test(preflight.headers.get('access-control-allow-methods') || ''));

    const local = await call('OPTIONS', '/api/login', { origin: 'http://localhost:8000' });
    eq('cors: localhost:8000 허용', local.headers.get('access-control-allow-origin'), 'http://localhost:8000');

    const loopback = await call('OPTIONS', '/api/login', { origin: 'http://127.0.0.1:8787' });
    eq('cors: 127.0.0.1 허용', loopback.headers.get('access-control-allow-origin'), 'http://127.0.0.1:8787');

    const evil = await call('OPTIONS', '/api/login', { origin: 'https://evil.example.com' });
    ok('cors: 미허용 오리진에 ACAO 없음', !evil.headers.get('access-control-allow-origin'),
      evil.headers.get('access-control-allow-origin'));

    const evilActual = await call('POST', '/api/login', {
      origin: 'https://evil.example.com',
      body: { username: 'boss', password: 'new-boss-1234' },
    });
    status('cors: 미허용 오리진 실제 요청 → 403', evilActual, 403);

    const allowedActual = await call('POST', '/api/login', {
      origin: 'https://rickynas1004.github.io',
      body: { username: 'boss', password: 'new-boss-1234' },
    });
    status('cors: 허용 오리진 로그인 → 200', allowedActual, 200);
    eq('cors: 로그인 응답 ACAO', allowedActual.headers.get('access-control-allow-origin'), 'https://rickynas1004.github.io');
    ok('cors: no-store 캐시 금지', /no-store/.test(allowedActual.headers.get('cache-control') || ''));
  }

  /* ---------- 12. 없는 경로 ---------- */
  {
    status('404: 없는 API', await call('GET', '/api/nope', { headers: bearer(state.adminToken) }), 404);
    status('405: 지원하지 않는 메서드', await call('PUT', '/api/admin/users/choi', {
      headers: bearer(state.adminToken),
    }), 405);
  }

  /* ---------- 13. 이메일 · 아이디 찾기 · 비밀번호 재설정 ---------- */
  {
    const readMail = opts.readMail || (async () => []);
    const MAIL_NOT_READY = 'mail_unavailable';
    const codeFrom = (mails) => {
      for (const m of mails) {
        const hit = /(?:^|[^0-9])(\d{6})(?:[^0-9]|$)/.exec(String(m.text || ''));
        if (hit) return hit[1];
      }
      return null;
    };

    // 가입: 이메일 필수
    status('register: 이메일 없음 → 400', await call('POST', '/api/register', {
      body: { username: 'noemail', displayName: '이메일없음', password: 'noemail-pass-1234', privacyAgreed: true },
    }), 400);
    status('register: 잘못된 이메일 → 400', await call('POST', '/api/register', {
      body: { username: 'noemail', displayName: '이메일없음', email: 'not-an-email', password: 'noemail-pass-1234', privacyAgreed: true },
    }), 400);

    const reg = await call('POST', '/api/register', {
      body: { username: 'sora', displayName: '김소라', email: '  Sora@Example.COM ', password: 'sora-pass-1234', privacyAgreed: true, ageOver14: true },
    });
    status('register: 이메일 포함 가입 → 201', reg, 201);
    eq('register: 이메일 소문자 정규화', reg.data.user.email, 'sora@example.com');
    ok('register: 해시·솔트 미노출', !('hash' in reg.data.user) && !('salt' in reg.data.user));
    state.soraToken = reg.data.token;

    status('register: 같은 이메일(대소문자 다름) → 409', await call('POST', '/api/register', {
      body: { username: 'sora2', displayName: '김소라2', email: 'SORA@example.com', password: 'sora2-pass-1234', privacyAgreed: true },
    }), 409);

    // 아이디 찾기
    if (opts.mailTest) {
      const before = (await readMail('sora@example.com')).length;
      const find = await call('POST', '/api/find-id', { body: { email: 'sora@example.com' } });
      status('find-id: 등록된 이메일 → 200', find, 200);
      eq('find-id: 안내 문구 고정', find.data.message, '등록된 이메일이라면 아이디 안내 메일을 보냈습니다.');
      const mails = await readMail('sora@example.com');
      ok('find-id: 메일 1통 발송(테스트 아웃박스)', mails.length === before + 1, `${before} → ${mails.length}`);
      const mail = mails[0] || {};
      ok('find-id: 메일 본문에 아이디', String(mail.text || '').includes('sora'), String(mail.text || '').slice(0, 80));
      ok('find-id: 메일 제목', String(mail.subject || '').includes('아이디'), String(mail.subject || ''));
      ok('find-id: 메일 본문에 비밀번호 없음', !/비밀번호\s*[:：]/.test(String(mail.text || '')));

      const beforeUnknown = (await readMail('nobody@example.com')).length;
      const unknown = await call('POST', '/api/find-id', { body: { email: 'nobody@example.com' } });
      status('find-id: 없는 이메일도 200', unknown, 200);
      eq('find-id: 없는 이메일 응답 동일', unknown.data.message, find.data.message);
      ok('find-id: 없는 이메일엔 메일 없음',
        (await readMail('nobody@example.com')).length === beforeUnknown);

      // 대소문자 섞인 이메일도 같은 계정을 찾는다
      const upper = await call('POST', '/api/find-id', { body: { email: 'SORA@Example.Com' } });
      status('find-id: 대소문자 무관 조회 → 200', upper, 200);
    } else {
      status('find-id: 메일 미설정 → 503', await call('POST', '/api/find-id', {
        body: { email: 'sora@example.com' },
      }), 503);
    }

    status('find-id: 이메일 형식 오류 → 400', await call('POST', '/api/find-id', { body: { email: 'nope' } }), 400);
    status('find-id: 이메일 누락 → 400', await call('POST', '/api/find-id', { body: {} }), 400);

    // 비밀번호 재설정 1단계
    const wrongEmail = await call('POST', '/api/forgot-password', {
      body: { username: 'sora', email: 'other@example.com' },
    });
    status('forgot: 이메일 불일치 → 200(동일 응답)', wrongEmail, 200);
    eq('forgot: 불일치 응답 문구 고정', wrongEmail.data.message,
      '등록된 아이디와 이메일이 일치하면 인증코드를 보냈습니다. 메일함을 확인하세요.');

    const forgot = await call('POST', '/api/forgot-password', {
      body: { username: 'sora', email: 'sora@example.com' },
    });
    status('forgot: 일치 → 200', forgot, 200);
    eq('forgot: 성공 응답도 같은 문구', forgot.data.message, wrongEmail.data.message);

    let code = null;
    if (opts.mailTest) code = codeFrom(await readMail('sora@example.com'));
    ok('forgot: 메일에서 6자리 인증코드 확인', !!code, String(code));

    status('forgot: 아이디 누락 → 400', await call('POST', '/api/forgot-password', {
      body: { email: 'sora@example.com' },
    }), 400);

    // 2단계 — 잘못된 코드
    const wrongCode = code === '000000' ? '111111' : '000000';
    const bad = await call('POST', '/api/reset-password', {
      body: { username: 'sora', code: wrongCode, newPassword: 'sora-new-1234' },
    });
    status('reset: 잘못된 코드 → 400', bad, 400);
    ok('reset: 남은 시도 횟수 안내', /회 더 시도/.test(String(bad.data.message || '')), String(bad.data.message));

    status('reset: 짧은 새 비밀번호 → 400', await call('POST', '/api/reset-password', {
      body: { username: 'sora', code: code || '123456', newPassword: 'short' },
    }), 400);
    status('reset: 코드 형식 오류 → 400', await call('POST', '/api/reset-password', {
      body: { username: 'sora', code: 'abc', newPassword: 'sora-new-1234' },
    }), 400);

    if (opts.mailTest) {
      const okReset = await call('POST', '/api/reset-password', {
        body: { username: 'sora', code, newPassword: 'sora-new-1234' },
      });
      status('reset: 올바른 코드 → 200', okReset, 200);
      ok('reset: 기존 세션 무효화', (await call('GET', '/api/me', { headers: bearer(state.soraToken) })).status === 401);
      status('reset: 옛 비밀번호 로그인 → 401', await call('POST', '/api/login', {
        body: { username: 'sora', password: 'sora-pass-1234' },
      }), 401);
      const reLogin = await call('POST', '/api/login', {
        body: { username: 'sora', password: 'sora-new-1234' },
      });
      status('reset: 새 비밀번호 로그인 → 200', reLogin, 200);
      state.soraToken = reLogin.data.token;
      eq('reset: mustChangePassword=false', reLogin.data.user.mustChangePassword, false);

      const reuse = await call('POST', '/api/reset-password', {
        body: { username: 'sora', code, newPassword: 'sora-again-1234' },
      });
      status('reset: 같은 코드 재사용 → 400', reuse, 400);
    }

    // 관리자 이메일 먼저 등록해 두고, 남의 이메일과 겹치는 경우를 시험한다
    const bossEmail = await call('PATCH', '/api/admin/users/boss', {
      headers: bearer(state.adminToken), body: { email: 'boss@example.com' },
    });
    status('admin: 관리자 이메일 등록 → 200', bossEmail, 200);
    eq('admin: 관리자 이메일', bossEmail.data.user.email, 'boss@example.com');

    // 내 정보에서 이메일 등록·변경
    status('me: 이메일 변경에 현재 비번 없음 → 400', await call('PATCH', '/api/me', {
      headers: bearer(state.soraToken),
      body: { email: 'sora.new@example.com' },
    }), 400);
    status('me: 이메일 변경에 현재 비번 틀림 → 400', await call('PATCH', '/api/me', {
      headers: bearer(state.soraToken),
      body: { email: 'sora.new@example.com', currentPassword: 'wrong-pass-1234' },
    }), 400);

    const changedEmail = await call('PATCH', '/api/me', {
      headers: bearer(state.soraToken),
      body: { email: 'Sora.New@Example.com', currentPassword: 'sora-new-1234' },
    });
    status('me: 이메일 변경 → 200', changedEmail, 200);
    eq('me: 변경된 이메일 정규화', changedEmail.data.user.email, 'sora.new@example.com');
    ok('me: changes 에 email', (changedEmail.data.changes || []).includes('email'), JSON.stringify(changedEmail.data.changes));

    status('me: 남의 이메일로 변경 → 409', await call('PATCH', '/api/me', {
      headers: bearer(state.soraToken),
      body: { email: 'boss@example.com', currentPassword: 'sora-new-1234' },
    }), 409);

    if (opts.mailTest) {
      const beforeNew = (await readMail('sora.new@example.com')).length;
      await call('POST', '/api/find-id', { body: { email: 'sora.new@example.com' } });
      ok('me: 새 이메일로 아이디 찾기 가능',
        (await readMail('sora.new@example.com')).length === beforeNew + 1);

      const beforeOld = (await readMail('sora@example.com')).length;
      await call('POST', '/api/find-id', { body: { email: 'sora@example.com' } });
      ok('me: 옛 이메일 인덱스 정리', (await readMail('sora@example.com')).length === beforeOld);
    }

    // 관리자: 이메일 포함 생성·수정
    const createdEmail = await call('POST', '/api/admin/users', {
      headers: bearer(state.adminToken),
      body: { username: 'choi', displayName: '최지인', email: 'choi@example.com', password: 'kim-pass-1234', role: 'user' },
    });
    status('admin: 이메일 포함 사용자 추가 → 201', createdEmail, 201);
    eq('admin: 응답에 이메일', createdEmail.data.user.email, 'choi@example.com');

    status('admin: 이메일 중복 생성 → 409', await call('POST', '/api/admin/users', {
      headers: bearer(state.adminToken),
      body: { username: 'choi2', displayName: '최지인2', email: 'choi@example.com', password: 'kim2-pass-1234' },
    }), 409);

    status('admin: 잘못된 이메일 → 400', await call('POST', '/api/admin/users', {
      headers: bearer(state.adminToken),
      body: { username: 'choi3', displayName: '최지인3', email: 'choi3@', password: 'kim3-pass-1234' },
    }), 400);

    const patchedEmail = await call('PATCH', '/api/admin/users/choi', {
      headers: bearer(state.adminToken),
      body: { email: 'choi.team@example.com' },
    });
    status('admin: 이메일 수정 → 200', patchedEmail, 200);
    eq('admin: 수정된 이메일', patchedEmail.data.user.email, 'choi.team@example.com');

    const listEmails = await call('GET', '/api/admin/users', { headers: bearer(state.adminToken) });
    ok('admin: 목록에 이메일 포함', listEmails.data.users.every(u => 'email' in u),
      JSON.stringify(listEmails.data.users[0]));

    // 관리자도 이메일 삭제(빈 값) 가능
    const cleared = await call('PATCH', '/api/admin/users/choi', {
      headers: bearer(state.adminToken),
      body: { email: '' },
    });
    status('admin: 이메일 비우기 → 200', cleared, 200);
    eq('admin: 이메일 비움', cleared.data.user.email, null);

    if (opts.mailTest) {
      const beforeDel = (await readMail('choi.team@example.com')).length;
      await call('PATCH', '/api/admin/users/choi', {
        headers: bearer(state.adminToken), body: { email: 'choi.team@example.com' },
      });
      await call('DELETE', '/api/admin/users/choi', { headers: bearer(state.adminToken) });
      await call('POST', '/api/find-id', { body: { email: 'choi.team@example.com' } });
      ok('admin: 사용자 삭제 후 이메일 인덱스 정리',
        (await readMail('choi.team@example.com')).length === beforeDel);
    } else {
      await call('DELETE', '/api/admin/users/choi', { headers: bearer(state.adminToken) });
    }

    // 인증코드 시도 횟수 제한 (5회)
    if (opts.mailTest) {
      const reg2 = await call('POST', '/api/register', {
        body: { username: 'han', displayName: '한지훈', email: 'han@example.com', password: 'han-pass-1234', privacyAgreed: true },
      });
      status('register: 두 번째 사용자 → 201', reg2, 201);
      await call('POST', '/api/forgot-password', { body: { username: 'han', email: 'han@example.com' } });
      const hanCode = codeFrom(await readMail('han@example.com'));
      const wrong = hanCode === '000000' ? '111111' : '000000';
      let last = null;
      for (let i = 0; i < 4; i++) {
        last = await call('POST', '/api/reset-password', {
          body: { username: 'han', code: wrong, newPassword: 'han-new-1234' },
        });
      }
      status('reset: 4번째 오답까지 400', last, 400);
      const fifth = await call('POST', '/api/reset-password', {
        body: { username: 'han', code: wrong, newPassword: 'han-new-1234' },
      });
      status('reset: 5번째 오답 → 429 잠금', fifth, 429);
      const locked = await call('POST', '/api/reset-password', {
        body: { username: 'han', code: hanCode || '123456', newPassword: 'han-new-1234' },
      });
      status('reset: 잠긴 뒤 정답도 429', locked, 429);

      // 메일 폭탄 방지 — 같은 사용자에게 5회 넘게 요청하면 429
      const rl = await call('POST', '/api/register', {
        body: { username: 'ratelimit', displayName: '제한시험', email: 'rl@example.com', password: 'rl-pass-1234', privacyAgreed: true },
      });
      status('register: 요청제한 시험 사용자 → 201', rl, 201);
      let rlLast = null;
      for (let i = 0; i < 6; i++) {
        rlLast = await call('POST', '/api/forgot-password', {
          body: { username: 'ratelimit', email: 'rl@example.com' },
        });
      }
      status('forgot: 같은 사용자 6회째 → 429', rlLast, 429);
    }

    // 테스트 아웃박스는 테스트 모드가 아니면 열리지 않는다
    if (!opts.mailTest) {
      status('outbox: 테스트 모드 아님 → 404', await call('GET', '/api/_mail/outbox'), 404);
    }
  }

  /* ---------- 14. 개인정보 동의 · 본인 회원 탈퇴(즉시 파기) ---------- */
  {
    const readMail14 = opts.readMail || (async () => []);

    // ① 동의 없이 가입하면 막히고 계정도 만들어지지 않는다
    const noConsent = await call('POST', '/api/register', {
      body: { username: 'nodagree', displayName: '동의없음', email: 'nodagree@example.com', password: 'nodagree-pass-1234' },
    });
    status('register: 개인정보 동의 없음 → 400', noConsent, 400);
    eq('register: 동의 없음 오류코드', noConsent.data.error, 'privacy_consent_required');
    status('register: 동의 없음 → 계정 미생성(로그인 401)', await call('POST', '/api/login', {
      body: { username: 'nodagree', password: 'nodagree-pass-1234' },
    }), 401);

    // ② 만 14세 미만으로 밝히면 거부
    const kid = await call('POST', '/api/register', {
      body: { username: 'kid14', displayName: '어린이', email: 'kid14@example.com', password: 'kid14-pass-1234', privacyAgreed: true, ageOver14: false },
    });
    status('register: ageOver14=false → 400', kid, 400);
    eq('register: 14세 미만 오류코드', kid.data.error, 'age_restricted');

    // ③ 동의하면 가입되고 동의 사실·시각이 사용자 레코드에 남는다
    const reg = await call('POST', '/api/register', {
      body: { username: 'byeuser', displayName: '탈퇴할사람', email: 'bye@example.com', password: 'bye-pass-1234', privacyAgreed: true, ageOver14: true },
    });
    status('register: 동의 후 가입 → 201', reg, 201);
    eq('register: privacyAgreed 저장', reg.data.user.privacyAgreed, true);
    ok('register: privacyAgreedAt 기록', /^\d{4}-\d{2}-\d{2}T/.test(String(reg.data.user.privacyAgreedAt || '')),
      String(reg.data.user.privacyAgreedAt));
    const byeToken = reg.data.token;
    const me = await call('GET', '/api/me', { headers: bearer(byeToken) });
    eq('me: 동의 시각 유지', me.data.user.privacyAgreedAt, reg.data.user.privacyAgreedAt);

    // ④ 탈퇴 확인 — 비밀번호 없음/틀림 → 400, 계정 유지
    const noPw = await call('DELETE', '/api/me', { headers: bearer(byeToken), body: {} });
    status('탈퇴: 비밀번호 없음 → 400', noPw, 400);
    eq('탈퇴: 비밀번호 없음 오류코드', noPw.data.error, 'missing_current_password');
    status('탈퇴: 비밀번호 틀림 → 400', await call('DELETE', '/api/me', {
      headers: bearer(byeToken), body: { currentPassword: 'wrong-pass-0000' },
    }), 400);
    status('탈퇴: 틀린 비번 후 계정 유지', await call('GET', '/api/me', { headers: bearer(byeToken) }), 200);
    status('탈퇴: 토큰 없이 호출 → 401', await call('DELETE', '/api/me', {
      body: { currentPassword: 'bye-pass-1234' },
    }), 401);

    // ⑤ 본인 확인 후 탈퇴 → 즉시 삭제, 기존 토큰·재로그인 불가
    const beforeDel = (await readMail14('bye@example.com')).length;
    const del = await call('DELETE', '/api/me', { headers: bearer(byeToken), body: { currentPassword: 'bye-pass-1234' } });
    status('탈퇴: 본인 확인 후 삭제 → 200', del, 200);
    eq('탈퇴: 삭제된 아이디 응답', del.data.deleted, 'byeuser');
    ok('탈퇴: purgedAt 기록', /^\d{4}-\d{2}-\d{2}T/.test(String(del.data.purgedAt || '')), String(del.data.purgedAt));
    status('탈퇴: 기존 토큰 무효 → 401', await call('GET', '/api/me', { headers: bearer(byeToken) }), 401);
    status('탈퇴: 재로그인 불가 → 401', await call('POST', '/api/login', {
      body: { username: 'byeuser', password: 'bye-pass-1234' },
    }), 401);

    // ⑥ 이메일 인덱스까지 지워져 같은 이메일로 다시 가입할 수 있다
    const reuse = await call('POST', '/api/register', {
      body: { username: 'byeuser2', displayName: '이메일재사용', email: 'bye@example.com', password: 'bye2-pass-1234', privacyAgreed: true },
    });
    status('탈퇴: 같은 이메일로 재가입 → 201', reuse, 201);

    // ⑦ POST /api/me/delete 별칭도 같은 동작
    const del2 = await call('POST', '/api/me/delete', {
      headers: bearer(reuse.data.token), body: { currentPassword: 'bye2-pass-1234' },
    });
    status('탈퇴: POST /api/me/delete 별칭 → 200', del2, 200);
    status('탈퇴: 별칭 삭제 후 로그인 401', await call('POST', '/api/login', {
      body: { username: 'byeuser2', password: 'bye2-pass-1234' },
    }), 401);

    // ⑧ 탈퇴한 계정의 이메일로는 아이디 안내 메일이 나가지 않는다(인덱스 정리 확인)
    if (opts.mailTest) {
      const afterDel = (await readMail14('bye@example.com')).length;
      await call('POST', '/api/find-id', { body: { email: 'bye@example.com' } });
      ok('탈퇴: 이메일 인덱스 정리(안내 메일 없음)',
        (await readMail14('bye@example.com')).length === afterDel, `${beforeDel} → ${afterDel}`);
    }

    // ⑨ 관리자 사용자 목록에서도 사라진다
    const list = await call('GET', '/api/admin/users', { headers: bearer(state.adminToken) });
    status('탈퇴: 관리자 목록 조회 → 200', list, 200);
    const names = (list.data.users || []).map(u => u.username);
    ok('탈퇴: 목록에 탈퇴 계정 없음',
      !names.includes('byeuser') && !names.includes('byeuser2'), names.join(','));

    // ⑩ 마지막 관리자는 탈퇴 제한(서비스 잠금 방지)
    const adminDel = await call('DELETE', '/api/me', {
      headers: bearer(state.adminToken), body: { currentPassword: 'new-boss-1234' },
    });
    status('탈퇴: 마지막 관리자 → 400', adminDel, 400);
    eq('탈퇴: 마지막 관리자 오류코드', adminDel.data.error, 'last_admin');
    status('탈퇴: 관리자 계정 유지', await call('GET', '/api/me', { headers: bearer(state.adminToken) }), 200);
  }

  console.log(`\n=== ${results.length - failures}/${results.length} 통과 ===`);
  return { results, failures };
}
