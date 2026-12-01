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
import re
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
SHOTS_PW = ROOT.parent.parent / "evidence" / "kmtca-radar-pw-toggle"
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
    SHOTS_PW.mkdir(parents=True, exist_ok=True)

    auth_dir = WORK / "auth-app"
    auth_dir.mkdir()
    for f in ["index.html", "sw.js", "manifest.json", "icon-192.png", "icon-512.png"]:
        shutil.copy2(APP_DIR / f, auth_dir / f)
    (auth_dir / "config.js").write_text(
        "window.RADAR_CONFIG = { apiBase: %s };\n" % json.dumps(WORKER_URL), encoding="utf-8")
    # data.js 는 인증 모드에서 로드되지 않아야 하므로 두지 않는다(로드되면 테스트가 잡아낸다).

    legacy_dir = WORK / "legacy-app"
    legacy_dir.mkdir()
    for f in ["index.html", "sw.js", "manifest.json", "icon-192.png", "icon-512.png"]:
        shutil.copy2(APP_DIR / f, legacy_dir / f)
    # 공개(레거시) 모드는 apiBase 가 비어 있어야 성립한다 — 운영 주소가 든 config.js 는 복사하지 않는다
    (legacy_dir / "config.js").write_text(
        "window.RADAR_CONFIG = { apiBase: \"\" };\n", encoding="utf-8")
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
            check("내 정보 수정 버튼", page.is_visible("#btnProfile"))
            check("대시보드 통계 렌더", page.locator("#dash .stat").count() >= 8,
                  str(page.locator("#dash .stat").count()))
            check("상단 부제에 수집 건수", "건" in page.inner_text("#subtitle"), page.inner_text("#subtitle"))
            page.screenshot(path=str(SHOTS / "03-dashboard.png"), full_page=False)

            # 부제 정확도 — 업로드한 공고 수와 같은지(데이터가 늘면 같이 바뀐다)
            sub = page.inner_text("#subtitle")
            expected_n = len(json.loads((APP_DIR / "data" / "notices.json").read_text(encoding="utf-8")))
            check(f"부제 공고 {expected_n:,}건 표기", f"{expected_n:,}" in sub, sub)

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
            check("관리자 폼에 이메일 입력란", page.is_visible("#ufEmail"))
            page.fill("#ufId", "friend1")
            page.fill("#ufName", "지인 하나")
            page.fill("#ufEmail", "friend1@example.com")
            page.fill("#ufPw", "friend1-pass-1234")
            page.select_option("#ufRole", "user")
            page.click("#ufSave")
            page.wait_for_selector('#usersBody [data-edit="friend1"]', timeout=10000)
            check("사용자 추가", "지인 하나" in page.inner_text("#usersBody"))
            check("사용자 목록에 이메일 표시", "friend1@example.com" in page.inner_text("#usersBody"))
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
            page.wait_for_selector("#profileModal.on", timeout=20000)
            check("초기 비번 로그인 시 변경 모달 자동 표시", page.is_visible("#profileModal"))
            page.fill("#pfCurrent", "friend1-reset-9999")
            page.fill("#pfNew", "friend1-final-0001")
            page.fill("#pfNew2", "friend1-final-0001")
            page.click("#pfSubmit")
            page.wait_for_selector("#profileModal", state="hidden", timeout=15000)
            check("본인 비밀번호 변경 성공", not page.is_visible("#profileModal"))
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

            page.click("#btnProfile")
            page.wait_for_selector("#profileModal.on")
            page.fill("#pfCurrent", "wrong-current")
            page.fill("#pfNew", "boss-new-5678")
            page.fill("#pfNew2", "boss-new-5678")
            page.click("#pfSubmit")
            page.wait_for_selector("#pfErr", state="visible", timeout=8000)
            check("현재 비번 틀림 → 모달 오류", "현재 비밀번호" in page.inner_text("#pfErr"))

            page.fill("#pfCurrent", ADMIN_PW)
            page.click("#pfSubmit")
            page.wait_for_selector("#profileModal", state="hidden", timeout=15000)
            check("관리자 본인 비번 변경", not page.is_visible("#profileModal"))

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
            merr3, mapi = [], []
            m.on("pageerror", lambda e: merr3.append(str(e)))
            m.on("dialog", lambda d: d.accept())
            m.on("request", lambda req: mapi.append(req.url) if "/api/" in req.url else None)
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

            # ---------- 8-1b. 비밀번호 보기(눈 모양) 토글 ----------
            m.click("#btnLogout")
            m.wait_for_selector("#gate", state="visible", timeout=15000)
            mapi.clear()          # 앞선 로그인 요청과 섮이지 않게 비운다

            layout = m.evaluate("""() => {
              const pws = [...document.querySelectorAll('input')].filter(i => i.closest('.pw'));
              return {
                inputs: document.querySelectorAll('input[type=password]').length,
                wrapped: pws.length,
                buttons: document.querySelectorAll('.pw-eye').length,
                uncovered: pws.filter(i => !i.parentNode.querySelector('.pw-eye')).length,
                textVisible: document.querySelectorAll('input[type=text]').length,
                btnTypes: [...document.querySelectorAll('.pw-eye')].map(b => b.type),
                labels: [...document.querySelectorAll('.pw-eye')].map(b => b.getAttribute('aria-label')),
                pressed: [...document.querySelectorAll('.pw-eye')].map(b => b.getAttribute('aria-pressed')),
              };
            }""")
            check("비밀번호 입력 칸 10칸 모두 눈 버튼 부착",
                  layout["inputs"] == 10 and layout["buttons"] == 10 and layout["wrapped"] == 10
                  and layout["uncovered"] == 0, json.dumps(layout, ensure_ascii=False))
            check("기본 상태는 모두 가림(type=password)", layout["textVisible"] == 0, str(layout["textVisible"]))
            check("눈 버튼은 type=button(폼 제출 방지)", set(layout["btnTypes"]) == {"button"}, str(set(layout["btnTypes"])))
            check("눈 버튼 aria-label=비밀번호 보기 / aria-pressed=false",
                  set(layout["labels"]) == {"비밀번호 보기"} and set(layout["pressed"]) == {"false"},
                  json.dumps([layout["labels"][:2], layout["pressed"][:2]], ensure_ascii=False))

            # 로그인 칸 — 누른 칸만 보이고, 폼이 제출되지 않는다
            m.fill("#loginId", ADMIN_ID)
            m.fill("#loginPw", "boss-new-5678")
            m.click(".pw:has(#loginPw) .pw-eye")
            m.wait_for_timeout(150)
            check("로그인 비번: 눈 클릭 → type=text", m.get_attribute("#loginPw", "type") == "text",
                  m.get_attribute("#loginPw", "type"))
            check("로그인 비번: 보이는 동안 값 유지", m.input_value("#loginPw") == "boss-new-5678")
            check("로그인 비번: aria-pressed=true·라벨=비밀번호 숨기기",
                  m.get_attribute(".pw:has(#loginPw) .pw-eye", "aria-pressed") == "true"
                  and m.get_attribute(".pw:has(#loginPw) .pw-eye", "aria-label") == "비밀번호 숨기기")
            check("눈 클릭만으로 로그인 요청이 나가지 않음",
                  m.is_visible("#gate") and m.is_visible("#loginForm") and not [u for u in mapi if "/api/login" in u],
                  str([u for u in mapi if "/api/login" in u]))
            m.screenshot(path=str(SHOTS_PW / "01-mobile-login-pw-shown.png"))

            m.click(".pw:has(#loginPw) .pw-eye")
            m.wait_for_timeout(120)
            check("한 번 더 누르면 다시 가림", m.get_attribute("#loginPw", "type") == "password")

            # 화면 전환·폼 초기화 시 자동으로 다시 가림
            m.click(".pw:has(#loginPw) .pw-eye")
            m.wait_for_timeout(120)
            m.click("#tabRegister")
            m.wait_for_selector("#registerForm", state="visible")
            check("회원가입 탭으로 전환하면 보였던 칸 자동 가림",
                  m.get_attribute("#loginPw", "type") == "password", m.get_attribute("#loginPw", "type"))
            m.fill("#regPw", "test-pass-1234")
            m.click(".pw:has(#regPw) .pw-eye")
            m.wait_for_timeout(150)
            check("회원가입 비번 토글", m.get_attribute("#regPw", "type") == "text")
            check("비밀번호 확인 칸은 따로 가림 유지(서로 간섭 없음)",
                  m.get_attribute("#regPw2", "type") == "password")
            box = m.evaluate("""() => {
              const i = document.getElementById('regPw');
              const r = i.getBoundingClientRect();
              const btn = i.parentNode.querySelector('.pw-eye').getBoundingClientRect();
              return { pad: parseFloat(getComputedStyle(i).paddingRight), iR: r.right, iL: r.left,
                       bR: btn.right, bL: btn.left, bH: btn.height, iH: r.height };
            }""")
            check("모바일 390px: 입력 텍스트 우측 여백 40px 이상(눈 아이콘과 겹치지 않음)",
                  box["pad"] >= 40, json.dumps(box))
            check("눈 아이콘이 입력 칸 안쪽에 정렬",
                  box["bR"] <= box["iR"] + 0.5 and box["bL"] >= box["iL"] and box["bH"] <= box["iH"] + 0.5,
                  json.dumps(box))
            check("모바일: 눈 버튼 추가 후 가로 스크롤 없음",
                  m.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 1"),
                  str(m.evaluate("() => [document.documentElement.scrollWidth, window.innerWidth]")))
            m.screenshot(path=str(SHOTS_PW / "02-mobile-register-pw-shown.png"))
            m.click("#tabLogin")
            m.wait_for_selector("#loginForm", state="visible")
            check("로그인 탭 복귀 시 자동 가림", m.get_attribute("#regPw", "type") == "password")

            # 로그인 후 내 정보·탈퇴 확인·관리자 사용자 폼
            m.fill("#loginId", ADMIN_ID)
            m.fill("#loginPw", "boss-new-5678")
            m.click("#loginBtn")
            m.wait_for_selector("#list .card", timeout=30000)
            m.click("#btnProfile")
            m.wait_for_selector("#profileModal.on", timeout=8000)
            for pid in ["#pfCurrent", "#pfNew", "#pfNew2"]:
                m.fill(pid, "placeholder-pass")
                m.click(f".pw:has({pid}) .pw-eye")
            m.wait_for_timeout(150)
            types = m.evaluate("() => ['pfCurrent','pfNew','pfNew2','delPw'].map(id => document.getElementById(id).type)")
            check("내 정보 수정: 현재·새 비번·확인 3칸 모두 보기 전환",
                  types == ["text", "text", "text", "password"], str(types))
            m.screenshot(path=str(SHOTS_PW / "03-mobile-profile-pw-shown.png"))
            m.click("#profileClose")
            m.wait_for_selector("#profileModal", state="hidden")
            m.click("#btnProfile")
            m.wait_for_selector("#profileModal.on")
            types2 = m.evaluate("() => ['pfCurrent','pfNew','pfNew2','delPw'].map(id => document.getElementById(id).type)")
            check("모달을 닫았다 다시 열면 모두 다시 가림", types2 == ["password"] * 4, str(types2))
            m.fill("#delPw", "boss-new-5678")
            m.click(".pw:has(#delPw) .pw-eye")
            m.wait_for_timeout(120)
            check("회원 탈퇴 확인 비번 토글", m.get_attribute("#delPw", "type") == "text")
            m.screenshot(path=str(SHOTS_PW / "04-mobile-profile-danger-pw-shown.png"))

            # 데스크톱(1280px)에서도 겹치지 않는지 — 같은 모달을 넓은 화면으로
            m.click("#profileClose")
            m.set_viewport_size({"width": 1280, "height": 900})
            m.click("#btnProfile")
            m.wait_for_selector("#profileModal.on")
            m.fill("#pfNew", "desktop-pass-1")
            m.click(".pw:has(#pfNew) .pw-eye")
            m.wait_for_timeout(150)
            dbox = m.evaluate("""() => {
              const i = document.getElementById('pfNew');
              const r = i.getBoundingClientRect();
              const btn = i.parentNode.querySelector('.pw-eye').getBoundingClientRect();
              return { pad: parseFloat(getComputedStyle(i).paddingRight), iR: r.right, bR: btn.right, bH: btn.height, iH: r.height };
            }""")
            check("데스크톱: 입력 우측 여백 확보·아이콘 칸 안쪽",
                  dbox["pad"] >= 40 and dbox["bR"] <= dbox["iR"] + 0.5 and dbox["bH"] <= dbox["iH"] + 0.5,
                  json.dumps(dbox))
            m.locator("#profileModal .inner").screenshot(path=str(SHOTS_PW / "05-desktop-profile-pw-shown.png"))
            m.click("#profileClose")
            m.set_viewport_size({"width": 390, "height": 844})

            m.click("#btnAdminUsers")
            m.wait_for_selector("#usersModal.on", timeout=8000)
            m.click("#btnAddUser")
            m.wait_for_selector("#userFormView", state="visible")
            m.fill("#ufPw", "init-pass-1234")
            m.click(".pw:has(#ufPw) .pw-eye")
            m.wait_for_timeout(120)
            check("관리자 사용자 폼 비번 토글", m.get_attribute("#ufPw", "type") == "text")
            m.screenshot(path=str(SHOTS_PW / "06-mobile-admin-user-form-pw-shown.png"))
            m.click("#ufCancel")
            m.wait_for_timeout(200)
            m.click("#btnAddUser")
            m.wait_for_selector("#userFormView", state="visible")
            check("사용자 폼을 다시 열면 가림으로 복원", m.get_attribute("#ufPw", "type") == "password")
            m.click("#usersClose")
            m.wait_for_selector("#usersModal", state="hidden")

            check("눈 토글 점검 중 페이지 오류 없음", not merr3, " | ".join(merr3[:3]))
            ctx3.close()

            # ---------- 8-2. 이메일 · 아이디 찾기 · 비밀번호 재설정 ----------
            ctx4 = browser.new_context(viewport={"width": 1280, "height": 900}, locale="ko-KR")
            p4 = ctx4.new_page()
            e4 = []
            p4.on("pageerror", lambda e: e4.append(str(e)))
            p4.on("dialog", lambda d: d.accept())
            p4.goto(APP_URL + "/index.html", wait_until="domcontentloaded")
            p4.wait_for_selector("#gate", state="visible", timeout=15000)

            check("게이트에 아이디 찾기 링크", p4.is_visible("#lnkFindId"))
            check("게이트에 비밀번호 재설정 링크", p4.is_visible("#lnkForgotPw"))
            p4.screenshot(path=str(SHOTS / "10-gate-links.png"))

            # 회원가입 — 이메일 필수 + 개인정보 동의
            p4.click("#tabRegister")
            p4.wait_for_selector("#registerForm", state="visible")
            check("회원가입 폼에 이메일 입력란", p4.is_visible("#regEmail"))
            check("회원가입에 만 14세 이상 확인 체크박스", p4.is_visible("#regAge14"))
            check("회원가입에 개인정보 수집·이용 동의 체크박스", p4.is_visible("#regPrivacy"))
            check("로그인 화면 하단에 개인정보 처리방침 링크", p4.is_visible("#lnkPrivacy"))
            name_label = p4.inner_text("label[for=regName]")
            check("이름 라벨이 '이름 (또는 별명)'", "이름 (또는 별명)" in name_label, name_label)
            consent_text = p4.inner_text("#regConsent")
            check("가입 화면에 수집 항목·목적·보관기간 요약",
                  ("수집 항목" in consent_text and "수집·이용 목적" in consent_text
                   and "회원 탈퇴 시까지" in consent_text), consent_text[:160])
            p4.fill("#regId", "friend2")
            p4.fill("#regName", "지인 둘")
            p4.fill("#regEmail", "Friend2@Example.com")
            p4.fill("#regPw", "friend2-pass-1234")
            p4.fill("#regPw2", "friend2-pass-1234")
            p4.screenshot(path=str(SHOTS / "11-register-email.png"))

            # 동의하지 않으면 가입이 진행되지 않는다
            p4.click("#registerBtn")
            p4.wait_for_selector("#registerErr", state="visible", timeout=8000)
            consent_err = p4.inner_text("#registerErr")
            check("동의 미체크 → 가입 차단", ("14세" in consent_err) or ("동의" in consent_err), consent_err)
            check("동의 미체크 시 게이트 유지", p4.is_visible("#gate"))
            p4.screenshot(path=str(SHOTS / "11b-register-consent-required.png"))

            # 처리방침 모달 — 로그인 화면에서 열림
            p4.click("#lnkPrivacy")
            p4.wait_for_selector("#privacyModal.on", timeout=5000)
            policy = p4.inner_text("#privacyModal")
            check("게이트에서 처리방침 모달 열림", "개인정보 처리방침" in policy)
            check("처리방침에 수집 항목·목적·보유기간",
                  ("수집하는 개인정보 항목" in policy and "수집·이용 목적" in policy
                   and "보유·이용 기간" in policy))
            check("처리방침에 즉시 파기 절차", "즉시" in policy and "삭제" in policy)
            check("처리방침에 국외 이전(Cloudflare·Google Apps Script)",
                  ("Cloudflare" in policy and "Google" in policy and "국외" in policy))
            check("처리방침에 만 14세 미만 제한", "14세 미만" in policy)
            check("처리방침에 문의처", "문의처" in policy)
            p4.screenshot(path=str(SHOTS / "11c-privacy-policy.png"))
            p4.click("#privacyClose")
            p4.wait_for_selector("#privacyModal", state="hidden", timeout=5000)

            # 동의 체크 후 가입
            p4.check("#regAge14")
            p4.check("#regPrivacy")
            p4.click("#registerBtn")
            p4.wait_for_selector("#list .card", timeout=30000)
            check("이메일 포함 회원가입 → 바로 로그인",
                  (not p4.is_visible("#gate")) and p4.inner_text("#whoName") == "지인 둘",
                  p4.inner_text("#whoName"))

            # 내 정보 수정 — 이메일 표시·변경(현재 비밀번호 필요)
            p4.click("#btnProfile")
            p4.wait_for_selector("#profileModal.on", timeout=8000)
            check("내 정보에 이메일 표시", p4.input_value("#pfEmail") == "friend2@example.com",
                  p4.input_value("#pfEmail"))
            p4.fill("#pfEmail", "friend2.new@example.com")
            p4.fill("#pfCurrent", "friend2-pass-1234")
            p4.screenshot(path=str(SHOTS / "12-profile-email.png"))
            p4.click("#pfSubmit")
            p4.wait_for_selector("#profileModal", state="hidden", timeout=20000)
            p4.click("#btnProfile")
            p4.wait_for_selector("#profileModal.on", timeout=8000)
            check("이메일 변경 반영", p4.input_value("#pfEmail") == "friend2.new@example.com",
                  p4.input_value("#pfEmail"))
            p4.click("#profileClose")
            p4.wait_for_selector("#profileModal", state="hidden")

            p4.click("#btnLogout")
            p4.wait_for_selector("#gate", state="visible", timeout=15000)

            # 아이디 찾기
            p4.click("#lnkFindId")
            p4.wait_for_selector("#recoverView", state="visible", timeout=8000)
            check("아이디 찾기 화면 전환", p4.is_visible("#findIdForm") and not p4.is_visible("#loginForm"))
            p4.fill("#findEmail", "friend2.new@example.com")
            p4.screenshot(path=str(SHOTS / "13-find-id.png"))
            p4.click("#findIdBtn")
            p4.wait_for_selector("#findIdOk", state="visible", timeout=20000)
            check("아이디 찾기 안내 문구", "아이디 안내 메일" in p4.inner_text("#findIdOk"),
                  p4.inner_text("#findIdOk"))
            try:
                box = requests.get(WORKER_URL + "/api/_mail/outbox",
                                   params={"to": "friend2.new@example.com"}, timeout=30).json()
                id_mail = box.get("mails", [])
            except Exception as exc:      # noqa: BLE001
                id_mail = []
                print("아웃박스 조회 실패:", exc, flush=True)
            check("아이디 안내 메일 실제 발송(테스트 아웃박스)",
                  any("friend2" in (m.get("text") or "") for m in id_mail),
                  str([m.get("subject") for m in id_mail]))

            # 비밀번호 재설정 (1단계 → 2단계)
            p4.click("#recoverBack")
            p4.wait_for_selector("#loginForm", state="visible", timeout=8000)
            p4.click("#lnkForgotPw")
            p4.wait_for_selector("#forgotForm", state="visible", timeout=8000)
            p4.fill("#forgotId", "friend2")
            p4.fill("#forgotEmail", "friend2.new@example.com")
            p4.screenshot(path=str(SHOTS / "14-forgot-form.png"))
            p4.click("#forgotBtn")
            p4.wait_for_selector("#resetForm", state="visible", timeout=20000)
            check("인증코드 입력 단계로 전환", p4.is_visible("#resetCode"))
            check("재설정 화면에 아이디 표시", p4.input_value("#resetId2") == "friend2")

            code = None
            try:
                box = requests.get(WORKER_URL + "/api/_mail/outbox",
                                   params={"to": "friend2.new@example.com"}, timeout=30).json()
                for m in box.get("mails", []):
                    found = re.findall(r"(?<!\d)(\d{6})(?!\d)", m.get("text") or "")
                    if found:
                        code = found[0]
                        break
            except Exception as exc:      # noqa: BLE001
                print("아웃박스 조회 실패:", exc, flush=True)
            check("재설정 메일에서 6자리 인증코드 확인", bool(code), str(code))

            wrong = "000000" if code != "000000" else "111111"
            p4.fill("#resetCode", wrong)
            p4.fill("#resetPw", "friend2-new-1234")
            p4.fill("#resetPw2", "friend2-new-1234")
            p4.click("#resetBtn")
            p4.wait_for_selector("#resetErr", state="visible", timeout=15000)
            check("잘못된 인증코드 차단", "올바르지" in p4.inner_text("#resetErr"), p4.inner_text("#resetErr"))
            p4.screenshot(path=str(SHOTS / "15-reset-wrong-code.png"))

            p4.fill("#resetCode", code or "")
            p4.click("#resetBtn")
            p4.wait_for_selector("#loginForm", state="visible", timeout=20000)
            check("재설정 후 로그인 화면 복귀", p4.input_value("#loginId") == "friend2",
                  p4.input_value("#loginId"))
            check("재설정 완료 안내", "재설정" in p4.inner_text("#loginOk"), p4.inner_text("#loginOk"))
            p4.screenshot(path=str(SHOTS / "16-reset-done.png"))

            p4.fill("#loginPw", "friend2-new-1234")
            p4.click("#loginBtn")
            p4.wait_for_selector("#list .card", timeout=30000)
            check("새 비밀번호로 로그인", not p4.is_visible("#gate"))

            p4.click("#btnLogout")
            p4.wait_for_selector("#gate", state="visible", timeout=15000)
            p4.fill("#loginId", "friend2")
            p4.fill("#loginPw", "friend2-pass-1234")
            p4.click("#loginBtn")
            p4.wait_for_selector("#loginErr", state="visible", timeout=10000)
            check("재설정 후 옛 비밀번호 거부", "올바르지" in p4.inner_text("#loginErr"))

            # ---------- 8-4. 본인 회원 탈퇴(개인정보 즉시 파기) ----------
            p4.fill("#loginId", "friend2")
            p4.fill("#loginPw", "friend2-new-1234")
            p4.click("#loginBtn")
            p4.wait_for_selector("#list .card", timeout=30000)
            check("탈퇴 전 로그인", not p4.is_visible("#gate"))

            p4.click("#btnProfile")
            p4.wait_for_selector("#profileModal.on", timeout=8000)
            check("내 정보 모달에 회원 탈퇴 영역", p4.is_visible("#delSubmit") and p4.is_visible("#delConfirm"))
            p4.click("#profilePrivacy")
            p4.wait_for_selector("#privacyModal.on", timeout=5000)
            check("앱 내부(내 정보)에서 처리방침 열림", "개인정보 처리방침" in p4.inner_text("#privacyModal"))
            p4.screenshot(path=str(SHOTS / "19-privacy-in-app.png"))
            p4.click("#privacyClose")
            p4.wait_for_selector("#privacyModal", state="hidden", timeout=5000)

            p4.fill("#delPw", "friend2-new-1234")
            p4.fill("#delConfirm", "아니오")
            p4.click("#delSubmit")
            p4.wait_for_selector("#delErr", state="visible", timeout=8000)
            check("탈퇴 확인 문구 불일치 차단", "탈퇴합니다" in p4.inner_text("#delErr"),
                  p4.inner_text("#delErr"))

            p4.fill("#delConfirm", "탈퇴합니다")
            p4.fill("#delPw", "wrong-pass-9999")
            p4.click("#delSubmit")
            p4.wait_for_timeout(1200)
            check("탈퇴: 현재 비밀번호 틀림 차단",
                  p4.is_visible("#delErr") and "올바르지" in p4.inner_text("#delErr"),
                  p4.inner_text("#delErr") if p4.is_visible("#delErr") else "오류 문구 없음")
            check("탈퇴 실패 후 계정 유지(모달 열림)", p4.is_visible("#profileModal"))
            p4.screenshot(path=str(SHOTS / "20-delete-wrong-pw.png"))

            p4.fill("#delPw", "friend2-new-1234")
            p4.click("#delSubmit")          # confirm 은 자동 수락
            p4.wait_for_selector("#gate", state="visible", timeout=25000)
            check("탈퇴 후 로그인 화면 복귀", p4.is_visible("#gate") and not p4.is_visible("#profileModal"))
            check("탈퇴 완료 안내", "탈퇴" in p4.inner_text("#loginOk"), p4.inner_text("#loginOk"))
            p4.screenshot(path=str(SHOTS / "21-after-delete.png"))

            p4.fill("#loginId", "friend2")
            p4.fill("#loginPw", "friend2-new-1234")
            p4.click("#loginBtn")
            p4.wait_for_selector("#loginErr", state="visible", timeout=12000)
            check("탈퇴 계정 재로그인 불가", "올바르지" in p4.inner_text("#loginErr"), p4.inner_text("#loginErr"))

            # 탈퇴한 계정의 이메일로 다시 가입할 수 있다(인덱스까지 삭제)
            p4.click("#tabRegister")
            p4.wait_for_selector("#registerForm", state="visible")
            p4.fill("#regId", "friend3")
            p4.fill("#regName", "지인 셋")
            p4.fill("#regEmail", "friend2.new@example.com")
            p4.fill("#regPw", "friend3-pass-1234")
            p4.fill("#regPw2", "friend3-pass-1234")
            p4.check("#regAge14")
            p4.check("#regPrivacy")
            p4.click("#registerBtn")
            p4.wait_for_selector("#list .card", timeout=30000)
            check("탈퇴 계정 이메일 재사용 가입",
                  (not p4.is_visible("#gate")) and p4.inner_text("#whoName") == "지인 셋",
                  p4.inner_text("#whoName"))

            # 관리자 시점에서도 탈퇴 계정이 목록에서 사라졌는지 확인
            try:
                adm = requests.post(WORKER_URL + "/api/login",
                                    json={"username": ADMIN_ID, "password": "boss-new-5678"}, timeout=60).json()
                users = requests.get(WORKER_URL + "/api/admin/users",
                                     headers={"Authorization": "Bearer " + (adm.get("token") or "")},
                                     timeout=30).json().get("users", [])
                names = [u.get("username") for u in users]
            except Exception as exc:      # noqa: BLE001
                names = []
                print("관리자 목록 조회 실패:", exc, flush=True)
            check("탈퇴 계정이 사용자 목록에서 사라짐", "friend2" not in names, ",".join(map(str, names)))
            check("탈퇴 계정 이메일은 새 계정(friend3)만 보유",
                  [u.get("username") for u in users if (u.get("email") or "") == "friend2.new@example.com"] == ["friend3"],
                  str([(u.get("username"), u.get("email")) for u in users]))

            # 마지막 관리자는 탈퇴할 수 없다(API)
            try:
                admin_token = adm.get("token") or ""
                last_admin = requests.delete(WORKER_URL + "/api/me",
                                             headers={"Authorization": "Bearer " + admin_token},
                                             json={"currentPassword": "boss-new-5678"}, timeout=60)
                check("마지막 관리자 탈퇴 차단(400)", last_admin.status_code == 400, last_admin.text[:160])
            except Exception as exc:      # noqa: BLE001
                check("마지막 관리자 탈퇴 차단(400)", False, str(exc))

            check("이메일·복구 흐름 페이지 오류 없음", not e4, " | ".join(e4[:3]))
            ctx4.close()

            # ---------- 8-3. 모바일: 게이트 링크와 복구 화면 ----------
            ctx5 = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2,
                                       is_mobile=True, has_touch=True, locale="ko-KR")
            m2 = ctx5.new_page()
            merr = []
            m2.on("pageerror", lambda e: merr.append(str(e)))
            m2.goto(APP_URL + "/index.html", wait_until="domcontentloaded")
            m2.wait_for_selector("#gate", state="visible", timeout=15000)
            check("모바일: 아이디 찾기·비밀번호 재설정 링크", m2.is_visible("#lnkFindId") and m2.is_visible("#lnkForgotPw"))
            m2.screenshot(path=str(SHOTS / "17-mobile-gate.png"))
            m2.click("#lnkForgotPw")
            m2.wait_for_selector("#recoverView", state="visible", timeout=8000)
            check("모바일: 가로 스크롤 없음",
                  m2.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 1"),
                  str(m2.evaluate("() => [document.documentElement.scrollWidth, window.innerWidth]")))
            m2.screenshot(path=str(SHOTS / "18-mobile-recover.png"))
            check("모바일 복구 화면 오류 없음", not merr, " | ".join(merr[:3]))
            ctx5.close()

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
