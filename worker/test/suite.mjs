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
    status('405: 지원하지 않는 메서드', await call('PUT', '/api/admin/users/kim', {
      headers: bearer(state.adminToken),
    }), 405);
  }

  console.log(`\n=== ${results.length - failures}/${results.length} 통과 ===`);
  return { results, failures };
}
