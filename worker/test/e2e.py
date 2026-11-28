#!/usr/bin/env python3
"""레이다 인증 모드 UI 종단 테스트 (실제 Worker + 실제 브라우저)

준비·실행을 한 번에 한다:
  1) 임시 앱 사본을 만들어 config.js 의 apiBase 를 로컬 Worker 로 바꾼다
  2) `wrangler dev` 로 Worker 를 띄우고, 최초 관리자 생성 + 실제 공고 데이터 업로드
  3) 정적 서버로 앱을 띄우고 Playwright(Chromium)로 로그인·관리자 UI 를 검증
  4) 스크린샷은 /workspace/evidence/kmtca-radar-auth/ 에 남긴다

실행: (worker 디렉터리에서)
  export LD_LIBRARY_PATH=/workspace/work/tools/pwlibs
  export PATH=/workspace/work/tools/node-v26.13.1-linux-x64/bin:$PATH
  python3 test/e2e.py
"""
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]          # apps/kmtca-radar
WORKER_DIR = Path(__file__).resolve().parents[0].parent
APP_DIR = WORKER_DIR.parent                         # apps/kmtca-radar
WORK = ROOT.parent.parent / "work" / "e2e"
SHOTS = ROOT.parent.parent / "evidence" / "kmtca-radar-auth"
WORKER_PORT = int(os.environ.get("E2E_WORKER_PORT", "8789"))
APP_PORT = int(os.environ.get("E2E_APP_PORT", "8010"))
LEGACY_PORT = APP_PORT + 1
WORKER_URL = f"http://127.0.0.1:{WORKER_PORT}"
APP_URL = f"http://127.0.0.1:{APP_PORT}"
LEGACY_URL = f"http://127.0.0.1:{LEGACY_PORT}"

ADMIN_ID, ADMIN_PW = "boss", "boss-pass-1234"
BOOTSTRAP_SECRET = "test-bootstrap-secret"
UPLOAD_SECRET = "test-upload-secret"

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("✔ " if cond else "✘ ") + name + ("" if cond or not detail else f"  →  {detail}"), flush=True)


def prepare_dirs():
    if WORK.exists():
        shutil.rmtree(WORK)
    WORK.mkdir(parents=True)
    SHOTS.mkdir(parents=True, exist_ok=True)

    auth_dir = WORK / "auth-app"
    auth_dir.mkdir()
    for f in ["index.html", "sw.js", "manifest.json", "icon-192.png", "icon-512.png"]:
        shutil.copy2(APP_DIR / f, auth_dir / f)
    (auth_dir / "config.js").write_text(
        "window.RADAR_CONFIG = { apiBase: %s };\n" % json.dumps(WORKER_URL), encoding="utf-8")
    # data.js 는 인증 모드에서 로드되지 않아야 하므로 두지 않는다(로드되면 테스트가 잡아낸다).

    legacy_dir = WORK / "legacy-app"
    legacy_dir.mkdir()
    for f in ["index.html", "sw.js", "config.js", "manifest.json", "icon-192.png", "icon-512.png"]:
        shutil.copy2(APP_DIR / f, legacy_dir / f)
    for f in ["data.js"]:
        os.symlink(APP_DIR / f, legacy_dir / f)
    for d in ["data"]:
        os.symlink(APP_DIR / d, legacy_dir / d)
    return auth_dir, legacy_dir


def wait_url(url, timeout=90):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                if r.status < 500:
                    return True
        except Exception:
            time.sleep(0.4)
    return False


def upload_real_data():
    payload = {
        "meta": json.loads((APP_DIR / "data" / "meta.json").read_text(encoding="utf-8")),
        "notices": json.loads((APP_DIR / "data" / "notices.json").read_text(encoding="utf-8")),
        "courses": json.loads((APP_DIR / "data" / "educations.json").read_text(encoding="utf-8")),
    }
    r = requests.post(WORKER_URL + "/api/admin/notices", json=payload,
                      headers={"X-Upload-Secret": UPLOAD_SECRET}, timeout=300)
    print("업로드:", r.status_code, r.text[:200], flush=True)
    return r.ok


def main():
    auth_dir, legacy_dir = prepare_dirs()

    env = dict(os.environ, CI="1", NO_COLOR="1")
    node_bin = os.environ.get("NODE_BIN") or shutil.which("node")
    if not node_bin:
        print("node 를 찾을 수 없습니다. PATH 에 Node 22+ 를 넣어 주세요.")
        return 1
    # 항상 깨끗한 KV 상태에서 시작
    shutil.rmtree(WORKER_DIR / "test" / ".state-e2e", ignore_errors=True)
    worker = subprocess.Popen(
        [node_bin, "node_modules/wrangler/bin/wrangler.js", "dev", "--port", str(WORKER_PORT),
         "--ip", "127.0.0.1", "--persist-to", "test/.state-e2e", "--log-level", "warn"],
        cwd=str(WORKER_DIR), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    servers = [
        subprocess.Popen([sys.executable, "-m", "http.server", str(APP_PORT), "--bind", "127.0.0.1",
                          "--directory", str(auth_dir)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
        subprocess.Popen([sys.executable, "-m", "http.server", str(LEGACY_PORT), "--bind", "127.0.0.1",
                          "--directory", str(legacy_dir)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
    ]

    try:
        if not wait_url(WORKER_URL + "/api/health"):
            print("wrangler dev 기동 실패")
            print(worker.stdout.read().decode()[-3000:])
            return 1
        if not (wait_url(APP_URL + "/index.html") and wait_url(LEGACY_URL + "/index.html")):
            print("정적 서버 기동 실패")
            return 1

        # 최초 관리자
        r = requests.post(WORKER_URL + "/api/bootstrap", json={
            "username": ADMIN_ID, "displayName": "나종철", "password": ADMIN_PW},
            headers={"X-Bootstrap-Secret": BOOTSTRAP_SECRET}, timeout=60)
        check("최초 관리자 계정 생성 (bootstrap 201)", r.status_code == 201, r.text[:200])
        if not upload_real_data():
            return 1

        with sync_playwright() as p:
            browser = p.chromium.launch()
            ctx = browser.new_context(viewport={"width": 1280, "height": 900}, locale="ko-KR")
            page = ctx.new_page()
            api_calls, data_js_calls, page_errors = [], [], []
            page.on("request", lambda req: (
                api_calls.append(req.url) if "/api/" in req.url else None,
                data_js_calls.append(req.url) if req.url.endswith("data.js") else None))
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.on("dialog", lambda d: d.accept())

            # ---------- 1. 게이트 ----------
            page.goto(APP_URL + "/index.html", wait_until="domcontentloaded")
            page.wait_for_selector("#gate", state="visible", timeout=15000)
            check("로그인 게이트 표시", page.is_visible("#gate"))
            check("게이트에서 앱 헤더 숨김", not page.is_visible("#topbar"))
            check("로그인 화면 제목", "레이더" in page.inner_text(".gate-card h2"), page.inner_text(".gate-card h2"))
            check("로그인 전 공고 데이터 요청 없음",
                  not [u for u in api_calls if "/api/notices" in u], str(api_calls))
            check("로그인 전 data.js 로드 없음", not data_js_calls, str(data_js_calls))
            check("로그인 전 window.RADAR_DATA 없음", page.evaluate("() => !window.RADAR_DATA"))
            page.screenshot(path=str(SHOTS / "01-login.png"), full_page=False)

            # ---------- 2. 잘못된 비밀번호 ----------
            page.fill("#loginId", ADMIN_ID)
            page.fill("#loginPw", "wrong-password")
            page.click("#loginBtn")
            page.wait_for_selector("#loginErr", state="visible", timeout=10000)
            err = page.inner_text("#loginErr")
            check("잘못된 비번 → 오류 문구", "비밀번호" in err and "올바르지" in err, err)
            page.screenshot(path=str(SHOTS / "02-login-error.png"))

            # ---------- 3. 정상 로그인 ----------
            page.fill("#loginPw", ADMIN_PW)
            page.click("#loginBtn")
            page.wait_for_selector("#list .card", timeout=30000)
            check("로그인 후 공고 카드 렌더", page.locator("#list .card").count() > 0)
            check("게이트 닫힘", not page.is_visible("#gate"))
            check("계정 표시(이름)", page.inner_text("#whoName") == "나종철", page.inner_text("#whoName"))
            check("계정 표시(권한)", page.inner_text("#whoRole") == "관리자")
            check("관리자에게 사용자 관리 버튼", page.is_visible("#btnAdminUsers"))
            check("비밀번호 변경 버튼", page.is_visible("#btnChangePw"))
            check("대시보드 통계 렌더", page.locator("#dash .stat").count() >= 8,
                  str(page.locator("#dash .stat").count()))
            check("상단 부제에 수집 건수", "건" in page.inner_text("#subtitle"), page.inner_text("#subtitle"))
            page.screenshot(path=str(SHOTS / "03-dashboard.png"), full_page=False)

            # 부제 정확도(2,119건)
            sub = page.inner_text("#subtitle")
            check("부제 2,119건 표기", "2,119" in sub or "2119" in sub, sub)

            # ---------- 4. 검색·상세(기존 기능 회귀) ----------
            page.fill("#q", "스마트공장")
            page.wait_for_timeout(400)
            n_search = page.locator("#list .card").count()
            check("검색 동작", n_search > 0, f"{n_search}건")
            page.click("#qClear")
            page.wait_for_timeout(200)

            page.locator("#list .card").first.click()
            page.wait_for_selector("#sheet.on", timeout=8000)
            sheet_text = page.inner_text("#sheetBody")
            check("상세 시트 열림(4대 정보 블록)", sheet_text.count("어떤 사업인지") == 1 and "접수 마감" in sheet_text)
            risk_blocks = page.locator(".block.warn").count()
            check("포스코DX 개인정보 문구 제거",
                  "포스코" not in sheet_text and "포스코" not in page.content(),
                  "포스코 발견")
            check("겸업 안내 일반화 문구", ("재직자(겸업 제한)" in sheet_text) or risk_blocks == 0,
                  sheet_text[:120])
            page.screenshot(path=str(SHOTS / "04-detail.png"))
            page.click("#btnClose")

            # ---------- 5. 사용자 관리 ----------
            page.click("#btnAdminUsers")
            page.wait_for_selector("#usersModal.on", timeout=5000)
            page.wait_for_selector('#usersBody [data-edit="boss"]', timeout=15000)
            body = page.inner_text("#usersBody")
            check("사용자 목록에 관리자", ADMIN_ID in body, body[:120])
            check("자기 자신 삭제 버튼 없음", page.locator('#usersBody [data-del="boss"]').count() == 0)

            page.click("#btnAddUser")
            page.wait_for_selector("#userFormView", state="visible")
            page.fill("#ufId", "friend1")
            page.fill("#ufName", "지인 하나")
            page.fill("#ufPw", "friend1-pass-1234")
            page.select_option("#ufRole", "user")
            page.click("#ufSave")
            page.wait_for_selector('#usersBody [data-edit="friend1"]', timeout=10000)
            check("사용자 추가", "지인 하나" in page.inner_text("#usersBody"))
            page.screenshot(path=str(SHOTS / "05-admin-users.png"))

            # 이름/권한 수정
            page.click('#usersBody [data-edit="friend1"]')
            page.wait_for_selector("#userFormView", state="visible")
            check("수정 모드 아이디 잠금", page.get_attribute("#ufId", "readonly") is not None)
            page.fill("#ufName", "지인 하나(수정)")
            page.select_option("#ufRole", "user")
            page.click("#ufSave")
            page.wait_for_timeout(1200)
            check("이름 수정 반영", "지인 하나(수정)" in page.inner_text("#usersBody"))

            # 비밀번호 재설정
            page.click('#usersBody [data-edit="friend1"]')
            page.fill("#ufPw", "friend1-reset-9999")
            page.click("#ufSave")
            page.wait_for_timeout(1500)
            check("비밀번호 초기화 후 '비번 변경 필요' 표시", "비번 변경 필요" in page.inner_text("#usersBody"))
            page.click("#usersClose")

            # ---------- 6. 일반 사용자 로그인 → 초기비번 안내 ----------
            page.click("#btnLogout")
            page.wait_for_selector("#gate", state="visible", timeout=15000)
            check("로그아웃 후 게이트", page.is_visible("#gate"))
            page.fill("#loginId", "friend1")
            page.fill("#loginPw", "friend1-pass-1234")
            page.click("#loginBtn")
            page.wait_for_selector("#loginErr", state="visible", timeout=8000)
            check("초기화 후 옛 비번 거부", "올바르지" in page.inner_text("#loginErr"))

            page.fill("#loginPw", "friend1-reset-9999")
            page.click("#loginBtn")
            page.wait_for_selector("#pwModal.on", timeout=20000)
            check("초기 비번 로그인 시 변경 모달 자동 표시", page.is_visible("#pwModal"))
            page.fill("#pwCurrent", "friend1-reset-9999")
            page.fill("#pwNew", "friend1-final-0001")
            page.fill("#pwNew2", "friend1-final-0001")
            page.click("#pwSubmit")
            page.wait_for_selector("#pwModal", state="hidden", timeout=15000)
            check("본인 비밀번호 변경 성공", not page.is_visible("#pwModal"))
            page.wait_for_timeout(500)
            check("일반 사용자에게 사용자 관리 버튼 숨김", not page.is_visible("#btnAdminUsers"))
            check("일반 사용자도 공고 열람", page.locator("#list .card").count() > 0)
            page.screenshot(path=str(SHOTS / "06-user-view.png"))

            # ---------- 7. 관리자 비밀번호 변경 + 세션 유지 ----------
            page.click("#btnLogout")
            page.wait_for_selector("#gate", state="visible", timeout=15000)
            page.fill("#loginId", ADMIN_ID)
            page.fill("#loginPw", ADMIN_PW)
            page.click("#loginBtn")
            page.wait_for_selector("#list .card", timeout=20000)

            page.click("#btnChangePw")
            page.wait_for_selector("#pwModal.on")
            page.fill("#pwCurrent", "wrong-current")
            page.fill("#pwNew", "boss-new-5678")
            page.fill("#pwNew2", "boss-new-5678")
            page.click("#pwSubmit")
            page.wait_for_selector("#pwErr", state="visible", timeout=8000)
            check("현재 비번 틀림 → 모달 오류", "현재 비밀번호" in page.inner_text("#pwErr"))

            page.fill("#pwCurrent", ADMIN_PW)
            page.click("#pwSubmit")
            page.wait_for_selector("#pwModal", state="hidden", timeout=15000)
            check("관리자 본인 비번 변경", not page.is_visible("#pwModal"))

            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector("#list .card", timeout=30000)
            check("새로고침 후 로그인 유지", not page.is_visible("#gate") and page.inner_text("#whoName") == "나종철")

            # ---------- 7-1. 서비스워커가 API 응답을 캐시하지 않는지 ----------
            sw = page.evaluate("""async () => {
              const names = await caches.keys();
              const out = [];
              for (const n of names) {
                const c = await caches.open(n);
                for (const req of await c.keys()) out.push(req.url);
              }
              return { controlled: !!navigator.serviceWorker.controller, cached: out };
            }""")
            api_cached = [u for u in sw["cached"] if "/api/" in u]
            check("서비스워커가 /api/* 응답을 캐시하지 않음", not api_cached, str(api_cached))
            check("서비스워커 제어 중(오프라인 캐시 동작)", sw["controlled"], str(sw["cached"][:3]))

            page.click("#btnLogout")
            page.wait_for_selector("#gate", state="visible", timeout=15000)
            page.fill("#loginId", ADMIN_ID)
            page.fill("#loginPw", "boss-new-5678")
            page.click("#loginBtn")
            page.wait_for_selector("#list .card", timeout=20000)
            check("변경한 새 비밀번호로 로그인", not page.is_visible("#gate"))

            # ---------- 8. 사용자 삭제 ----------
            page.click("#btnAdminUsers")
            page.wait_for_selector('#usersBody [data-del="friend1"]', timeout=10000)
            page.click('#usersBody [data-del="friend1"]')   # confirm 은 자동 수락
            page.wait_for_timeout(1500)
            check("사용자 삭제", "friend1" not in page.inner_text("#usersBody"))
            page.click("#usersClose")

            # ---------- 8-1. 모바일(폴드 접은 화면) 레이아웃 ----------
            ctx3 = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2,
                                       is_mobile=True, has_touch=True, locale="ko-KR")
            m = ctx3.new_page()
            m.goto(APP_URL + "/index.html", wait_until="domcontentloaded")
            m.wait_for_selector("#gate", state="visible", timeout=15000)
            m.screenshot(path=str(SHOTS / "08-mobile-login.png"))
            m.fill("#loginId", ADMIN_ID)
            m.fill("#loginPw", "boss-new-5678")
            m.click("#loginBtn")
            m.wait_for_selector("#list .card", timeout=30000)
            check("모바일: 로그인 후 대시보드", m.locator("#list .card").count() > 0)
            check("모바일: 계정 바·관리 버튼 보임",
                  m.is_visible("#whoName") and m.is_visible("#btnAdminUsers"))
            check("모바일: 가로 스크롤 없음",
                  m.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 1"),
                  str(m.evaluate("() => [document.documentElement.scrollWidth, window.innerWidth]")))
            m.screenshot(path=str(SHOTS / "09-mobile-dashboard.png"))
            ctx3.close()

            check("콘솔/페이지 오류 없음", not page_errors, " | ".join(page_errors[:3]))

            # ---------- 9. 로그인 전 캐시 확인은 별도 컨텍스트 ----------
            ctx.close()

            # ---------- 10. 공개(레거시) 모드 회귀 ----------
            ctx2 = browser.new_context(viewport={"width": 1280, "height": 900}, locale="ko-KR")
            p2 = ctx2.new_page()
            legacy_errors = []
            p2.on("pageerror", lambda e: legacy_errors.append(str(e)))
            p2.goto(LEGACY_URL + "/index.html", wait_until="load")
            p2.wait_for_selector("#list .card", timeout=30000)
            check("공개 모드: 로그인 없이 공고 표시", p2.locator("#list .card").count() > 0)
            check("공개 모드: 게이트 없음", not p2.is_visible("#gate"))
            check("공개 모드: 계정 바 숨김", not p2.is_visible("#accountbar"))
            check("공개 모드: 오류 없음", not legacy_errors, " | ".join(legacy_errors[:3]))
            p2.screenshot(path=str(SHOTS / "07-legacy-public.png"))
            ctx2.close()
            browser.close()

        # ---------- 11. collect.py 업로드 함수 실동작 ----------
        sys.path.insert(0, str(APP_DIR))
        import collect  # noqa: E402  (수집기는 import 시 수집을 실행하지 않는다)
        data = {
            "meta": json.loads((APP_DIR / "data" / "meta.json").read_text(encoding="utf-8")),
            "notices": json.loads((APP_DIR / "data" / "notices.json").read_text(encoding="utf-8")),
            "educations": json.loads((APP_DIR / "data" / "educations.json").read_text(encoding="utf-8")),
        }
        uploaded = collect.upload_payload(data, WORKER_URL + "/api/admin/notices", UPLOAD_SECRET)
        check("collect.py --upload 경로 동작", uploaded)
        health = requests.get(WORKER_URL + "/api/health", timeout=30).json()
        check("업로드 후 /api/health 반영", health.get("data", {}).get("notices") == len(data["notices"]),
              str(health.get("data")))

        ok = sum(1 for _, c in results if c)
        print(f"\n=== {ok}/{len(results)} 통과 ===  스크린샷: {SHOTS}", flush=True)
        return 0 if ok == len(results) else 1
    finally:
        for s in servers:
            s.terminate()
        worker.terminate()
        try:
            worker.wait(timeout=10)
        except Exception:
            worker.kill()


if __name__ == "__main__":
    sys.exit(main())
