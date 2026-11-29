# 경영지도사·AX 공고 레이더 — 인증·관리 API (Cloudflare Worker + KV)

지인 공유용 로그인과 사용자·관리자 관리를 담당하는 백엔드입니다.
프론트엔드(GitHub Pages)는 그대로 두고, 공고 데이터와 계정은 이 Worker(+KV)에 둡니다.

```
worker/
├ wrangler.toml        Worker 설정 (KV 바인딩 RADAR_KV)
├ src/index.js         API 본체 (라우팅·인증·사용자 관리·공고 업로드)
├ test/suite.mjs        API 통합 테스트 92개 (시나리오 본문)
├ test/run.mjs          Node 인프로세스 실행 (KV만 메모리로 교체)
├ test/run-http.mjs     실제 `wrangler dev`(workerd + Miniflare KV)로 실행
├ test/e2e.py           실제 브라우저(Playwright) UI 종단 테스트 50개
└ .dev.vars             로컬 개발용 시크릿 (git 제외)
```

## 배포 순서 (사용자 Cloudflare 계정 필요)

### 1) 로그인 (둘 중 하나)

```bash
# (A) 브라우저 로그인 — 가장 간단
npx wrangler login

# (B) API 토큰 — 원격/자동화에 적합
#    Cloudflare 대시보드 → My Profile → API Tokens → Create Token
#    권한: Account · Workers Scripts:Edit, Account · Workers KV Storage:Edit
export CLOUDFLARE_API_TOKEN=...
export CLOUDFLARE_ACCOUNT_ID=...
```

### 2) KV 네임스페이스 만들고 `wrangler.toml` 에 ID 채우기

```bash
npx wrangler kv namespace create RADAR_KV            # → id
npx wrangler kv namespace create RADAR_KV --preview  # → preview_id
```

`wrangler.toml` 의 `REPLACE_WITH_KV_NAMESPACE_ID`, `REPLACE_WITH_KV_PREVIEW_NAMESPACE_ID` 를 교체합니다.

### 3) 시크릿 3개 등록

```bash
openssl rand -base64 48 | npx wrangler secret put TOKEN_SECRET      # 세션 토큰 서명 키
openssl rand -base64 32 | npx wrangler secret put BOOTSTRAP_SECRET  # 최초 관리자 생성용 (1회)
openssl rand -base64 32 | npx wrangler secret put UPLOAD_SECRET     # 수집기 업로드용
```

### 3-1) 메일 발송 설정 (아이디 찾기 · 비밀번호 재설정) — 하나만 있으면 됩니다

| 방식 | 필요한 값 | 발송 |
|---|---|---|
| Google Apps Script 웹 앱 | `MAIL_WEBHOOK_URL`, `MAIL_WEBHOOK_SECRET`(선택) | `POST` JSON `{to, subject, text, html, secret}` |
| Brevo | `BREVO_API_KEY`, `MAIL_FROM`, `MAIL_FROM_NAME`(선택) | `POST https://api.brevo.com/v3/smtp/email` |
| Resend | `RESEND_API_KEY`, `MAIL_FROM`, `MAIL_FROM_NAME`(선택) | `POST https://api.resend.com/emails` |
| 로컬 테스트 | `MAIL_TEST_MODE=true` (운영에서는 무시) | 실제 발송 대신 KV `mail:outbox:*` 에 1시간 보관 |

```bash
npx wrangler secret put MAIL_WEBHOOK_URL
npx wrangler secret put MAIL_WEBHOOK_SECRET
```

앱스크립트 웹 앱은 `doPost`에서 `secret` 을 확인하고 `ContentService.createTextOutput('{"ok":true}')` 를 돌려주면 됩니다.
`redirect: 'follow'`(기본 `fetch`)로 302를 따라가야 `{"ok":true}` 를 받습니다.
설정이 없으면 `/api/find-id`·`/api/forgot-password` 는 `503 mail_unavailable` 로 답합니다(계정 존재 여부는 드러나지 않음).
설정 상태는 `GET /api/health` 의 `mail` 항목에서 확인할 수 있습니다(비밀값은 나오지 않음).

### 4) 배포

```bash
npx wrangler deploy
# 예: https://kmtca-radar-api.<계정>.workers.dev
curl https://kmtca-radar-api.<계정>.workers.dev/api/health
```

### 5) 최초 관리자 1명 생성 (워커당 1회만 가능)

```bash
curl -X POST https://kmtca-radar-api.<계정>.workers.dev/api/bootstrap \
  -H 'Content-Type: application/json' \
  -H 'X-Bootstrap-Secret: <BOOTSTRAP_SECRET 값>' \
  -d '{"username":"najongcheol","displayName":"나종철","password":"<8자 이상 비밀번호>"}'
```

이미 관리자가 있으면 `409 already_bootstrapped` 로 막힙니다.
생성 후에는 `BOOTSTRAP_SECRET` 을 지워도 됩니다(`npx wrangler secret delete BOOTSTRAP_SECRET`).

### 6) 프론트엔드 연결 (GitHub Pages)

`apps/kmtca-radar/config.js` 한 줄만 바꿉니다.

```js
window.RADAR_CONFIG = { apiBase: "https://kmtca-radar-api.<계정>.workers.dev" };
```

- 값이 비어 있으면 지금처럼 공개 모드(로그인 없음)로 동작합니다.
- 값을 넣으면 로그인 게이트가 켜지고, 로그인 전에는 공고 데이터를 요청하지 않습니다.
- ⚠ **공고 사본 주의**: 게이트는 화면만 가립니다. 저장소에 있는 `data.js`(3.7MB, 전체 공고)는 Pages 주소로
  직접 열립니다. 공고까지 막으려면 `collect.py --no-data-js` 로 수집하고 저장소에서 `data.js` 를 제거하세요
  (제거하면 공개 모드는 동작하지 않음).
- CORS 허용 오리진은 `https://rickynas1004.github.io` 와 `http://localhost:*`, `http://127.0.0.1:*` 입니다.
  (`wrangler.toml` 의 `[vars] ALLOWED_ORIGINS` 로 추가 가능)

### 7) 공고 데이터 올리기 (수집 후 자동 업로드)

```bash
cd apps/kmtca-radar
RADAR_UPLOAD_SECRET=<UPLOAD_SECRET 값> python3 collect.py \
  --upload-url https://kmtca-radar-api.<계정>.workers.dev/api/admin/notices
```

`--upload-secret` 을 직접 줘도 되고, 환경변수 `RADAR_UPLOAD_SECRET` 을 쓰면 명령에 남지 않습니다.
업로드 실패는 수집 결과(`data/`, `data.js`)를 건드리지 않습니다.

## API

| 메서드 | 경로 | 권한 | 설명 |
|---|---|---|---|
| GET | `/api/health` | 공개 | 상태·마지막 업로드 정보·메일 설정 상태 |
| POST | `/api/login` | 공개 | `{username,password}` → `{token, user}` |
| POST | `/api/register` | 공개 | `{username,displayName,email,password}` → 바로 세션 발급 |
| POST | `/api/find-id` | 공개 | `{email}` → 등록된 이메일이면 아이디 안내 메일(응답은 항상 동일) |
| POST | `/api/forgot-password` | 공개 | `{username,email}` → 6자리 인증코드 메일(응답은 항상 동일) |
| POST | `/api/reset-password` | 공개 | `{username,code,newPassword}` → 새 비밀번호 저장·기존 세션 무효 |
| GET | `/api/me` | 로그인 | 내 정보·세션 만료 |
| PATCH | `/api/me` · POST `/api/me/profile` | 로그인 | 이름·이메일·비밀번호 수정(이메일 변경은 현재 비밀번호 확인) |
| POST | `/api/me/password` | 로그인 | 현재 비번 확인 후 변경(새 토큰 발급, 다른 기기 세션 무효) |
| GET | `/api/notices` | 로그인 | KV `radar_payload` (`meta`, `notices`, `courses`) |
| GET | `/api/admin/users` | 관리자 | 사용자 목록(해시·솔트 제외) |
| POST | `/api/admin/users` | 관리자 | 사용자 추가 `{username,displayName,email?,password,role}` |
| PATCH | `/api/admin/users/:username` | 관리자 | 이름·이메일·권한·활성·비밀번호 재설정 |
| DELETE | `/api/admin/users/:username` | 관리자 | 사용자 삭제(자기 자신 불가) |
| POST | `/api/admin/notices` | 관리자 또는 `X-Upload-Secret` | 공고 데이터 업로드 |
| POST | `/api/bootstrap` | `X-Bootstrap-Secret` | 최초 관리자 1회 생성(이후 409) |
| GET | `/api/_mail/outbox` | 테스트 전용 | `MAIL_TEST_MODE` + 비운영에서만 열리는 발송 아웃박스 |

오류는 `{ ok:false, error:"code", message:"한국어 안내" }` 형태로 돌려줍니다.

## 보안 설계

- **비밀번호**: PBKDF2-SHA256, 100,000회, 사용자별 16바이트 난수 솔트. 평문·해시 모두 응답에 나가지 않습니다.
  (Cloudflare Workers WebCrypto 의 PBKDF2 반복 상한이 100,000회입니다.)
  반복 횟수는 `[vars] PBKDF2_ITERATIONS` 로 조절할 수 있고, **사용자별로 저장된 횟수**로 검증하므로
  나중에 값을 바꿔도 기존 계정은 그대로 로그인됩니다.
- **세션**: `HMAC-SHA256` 서명 토큰, 기본 7일. 토큰에는 아이디·토큰버전·발급·만료만 담고,
  권한·활성 상태는 매 요청 KV에서 다시 읽습니다(권한 회수·계정 중지가 즉시 반영).
- **세션 무효화**: 비밀번호 변경/관리자 재설정 시 `tokenVersion` 을 올려 다른 기기의 토큰을 즉시 만료.
- **무차별 대입**: 같은 아이디+IP로 10회 실패하면 10분간 429. 없는 아이디도 같은 시간이 걸리도록 더미 해시 계산.
- **계정 찾기(이메일)**: 응답 문구가 계정·이메일 존재 여부를 드러내지 않습니다. 아이디 찾기는 IP 20회/시간·이메일 5회/시간,
  비밀번호 재설정은 IP 20회/10분·아이디 5회/10분으로 제한합니다.
- **재설정 코드**: 6자리 숫자를 `SHA-256(아이디:솔트:코드)` 로만 저장(KV TTL 600초, 최대 5회). 성공 시 코드 삭제 +
  `tokenVersion` 증가로 모든 기존 세션 무효화. 5회를 넘기면 그 코드는 잠깁니다.
- **이메일 인덱스**: `email:<정규화 이메일>` → 아이디. 가입·본인 수정·관리자 수정·삭제 때 함께 맞추고,
  비밀번호 재설정의 복구 통로라 본인이 이메일을 바꿀 때는 현재 비밀번호를 확인합니다.
- **자가 보호**: 자기 자신 삭제·권한 해제·비활성화 불가, 마지막 관리자 보호.
- **전송**: 응답은 `Cache-Control: no-store`, `Vary: Origin`. 허용 목록 밖 오리진은 403 + CORS 헤더 미부여.
- **서비스워커**: `/api/*` 와 외부 오리진은 절대 캐시하지 않습니다(`sw.js`).
- **저장 위치**: 토큰은 브라우저 `localStorage`. 공용 PC에서는 로그아웃하도록 안내하세요.

## 로컬 테스트

```bash
cd apps/kmtca-radar/worker
npm install                     # 최초 1회 (wrangler)

npm test                        # 152개: Node 인프로세스(메모리 KV)
npm run test:http               # 152개: 실제 workerd + Miniflare KV (wrangler dev 자동 기동)
python3 test/e2e.py             # 73개: 실제 Chromium 으로 로그인·관리자·아이디 찾기·비밀번호 재설정 UI 검증

# 배포된 운영 사이트 검증(실브라우저 + 실제 Worker). 테스트 계정은 끝에 관리자 화면에서 삭제한다.
RADAR_ADMIN_PW=... RADAR_TEST_EMAIL=you@example.com python3 test/live-verify.py
#   SKIP_SIGNUP=1 SKIP_FIND_ID=1 로 재실행하면 계정 생성·실메일 발송을 건너뛴다
```

`test/e2e.py` 는 임시 앱 사본(`work/e2e/`)을 만들고, `wrangler dev`(8789)와 정적 서버(8010/8011)를
띄운 뒤 실제 공고 2,119건을 업로드해 화면을 검증합니다. 스크린샷은 `evidence/kmtca-radar-auth/` 에 남습니다.
(브라우저가 없는 환경에서는 `LD_LIBRARY_PATH` 로 Chromium 의존 라이브러리를 지정해야 할 수 있습니다.)

## 운영 메모

- **플랜과 CPU 한도**: Workers Free 는 요청당 CPU **10ms** 입니다. PBKDF2 100,000회는 약 **16ms** 라서
  로그인·비밀번호 변경이 `Worker exceeded resource limits`(1102)로 실패할 수 있습니다.
  - 유료 플랜($5/월, 기본 CPU 30초) → 그대로 사용
  - 무료 플랜 → `wrangler.toml` 의 `PBKDF2_ITERATIONS = "5000"` 주석을 해제(로그인 ~1ms).
    무료·소규모 공유용이면 로그인 실패 10회/10분 제한과 함께 충분한 수준입니다.
  - 공고 조회(`/api/notices`)는 해시를 하지 않아 CPU 한도와 무관합니다.
- 사용자 100명 규모까지 KV 무료/저가 한도에서 충분합니다(읽기 위주). KV 무료: 읽기 10만/일, 쓰기 1천/일, 1GB.
- KV 는 지역 간 **최종 일관성**입니다. 새 계정·비밀번호 변경이 다른 지역에 반영되기까지 수십 초 걸릴 수 있습니다(같은 지역 로그인은 즉시).
- 데이터 백업: `npx wrangler kv key get --namespace-id <ID> radar_payload > backup.json`
- 공고 업로드는 하루 1~2회 `collect.py` 실행 시 자동으로 갱신됩니다.
