#!/usr/bin/env python3
"""운영(라이브) 개인정보보호법 대응 검증 — 동의·처리방침·본인 탈퇴

실제 운영 주소(Cloudflare Pages + Workers)에서 확인한다.
  1) 동의 없이 가입 요청 → 400 privacy_consent_required
  2) 로그인 화면에서 개인정보 처리방침 모달 열람(수집 항목·목적·보관기간·국외 이전·14세·문의처)
  3) 회원가입 화면의 만 14세 이상 + 수집·이용 동의 체크(미체크 시 차단)
  4) 테스트 계정 실제 가입 → 내 정보 모달의 회원 탈퇴 영역
  5) 잘못된 확인문구·비밀번호 차단 → 정상 탈퇴 → 로그인 화면 복귀 → 재로그인 불가
  6) 탈퇴 계정의 이메일로 재가입 가능(이메일 인덱스까지 삭제) — 만든 계정은 바로 다시 탈퇴해 정리
  7) 관리자 토큰으로 사용자 목록 확인(테스트 계정이 남지 않았는지)

관리자 비밀번호는 필요 없다(관리자 토큰 파일 또는 환경변수 사용).

실행:
  export LD_LIBRARY_PATH=/workspace/work/tools/pwlibs
  RADAR_ADMIN_TOKEN=... python3 test/live-privacy-verify.py
"""
import json
import os
import sys
import time

import requests
from playwright.sync_api import sync_playwright

APP = os.environ.get("RADAR_APP_URL", "https://ktmc-info-radar.pages.dev")
API = os.environ.get("RADAR_API_URL", "https://kmtca-radar-api.rickynas7.workers.dev")
SHOTS = os.environ.get("RADAR_SHOTS", "/workspace/evidence/kmtca-radar-privacy-live")
ADMIN_TOKEN = os.environ.get("RADAR_ADMIN_TOKEN", "").strip()
if not ADMIN_TOKEN:
    tok_path = "/workspace/work/kmtca-radar-deploy/login.json"
    try:
        with open(tok_path, encoding="utf-8") as fp:
            ADMIN_TOKEN = json.loads(fp.readline()).get("token", "")
    except Exception:  # noqa: BLE001
        ADMIN_TOKEN = ""

TEST_ID = os.environ.get("RADAR_TEST_ID", "pchk1129")
TEST_EMAIL = os.environ.get("RADAR_TEST_EMAIL", "privacy.check.1129@example.com")
TEST_PW = os.environ.get("RADAR_TEST_PW", "pchk-1129-pass")

os.makedirs(SHOTS, exist_ok=True)
results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("✔ " if cond else "✘ ") + name + ("" if cond or not detail else f"  →  {detail}"), flush=True)


def api(method, path, body=None, token=None):
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    r = requests.request(method, API + path, json=body, headers=headers, timeout=60)
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        data = {}
    return r.status_code, data


def main():
    # ---------- 0. 기본 상태 ----------
    st, health = api("GET", "/api/health")
    check("health 200", st == 200, str(st))
    check("운영 환경", health.get("environment") == "production", str(health.get("environment")))
    check("공고 데이터 유지", (health.get("data") or {}).get("notices", 0) > 2000, str(health.get("data")))

    # ---------- 1. 동의 없이 가입 차단(API) ----------
    st, data = api("POST", "/api/register", {
        "username": "noprivacy", "displayName": "동의없음",
        "email": "noprivacy@example.com", "password": "noprivacy-pass-1234",
    })
    check("동의 없이 가입 → 400", st == 400, f"{st} {data}")
    check("동의 없이 가입 오류코드 privacy_consent_required",
          data.get("error") == "privacy_consent_required", str(data.get("error")))

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1280, "height": 900}, locale="ko-KR")
        page = ctx.new_page()
        errs, api_calls = [], []
        page.on("pageerror", lambda e: errs.append(str(e)))
        page.on("dialog", lambda d: d.accept())
        page.on("request", lambda r: api_calls.append(r.url) if "/api/register" in r.url else None)

        # ---------- 2. 로그인 화면 · 처리방침 ----------
        page.goto(APP + "/", wait_until="domcontentloaded")
        page.wait_for_selector("#gate", state="visible", timeout=30000)
        check("라이브 로그인 게이트 표시", page.is_visible("#gate"))
        check("게이트 하단 개인정보 처리방침 링크", page.is_visible("#lnkPrivacy"), "링크 없음")
        page.screenshot(path=f"{SHOTS}/01-gate.png")

        page.click("#lnkPrivacy")
        page.wait_for_selector("#privacyModal.on", timeout=8000)
        policy = page.inner_text("#privacyModal")
        for label, needle in [
            ("수집 항목", "수집하는 개인정보 항목"),
            ("수집·이용 목적", "수집·이용 목적"),
            ("보유·이용 기간(탈퇴 시까지)", "보유·이용 기간"),
            ("즉시 파기", "즉시"),
            ("위탁·국외 이전 Cloudflare", "Cloudflare"),
            ("위탁·국외 이전 Google", "Google"),
            ("만 14세 미만 제한", "14세 미만"),
            ("문의처", "문의처"),
            ("이용자 권리", "이용자의 권리"),
        ]:
            check(f"처리방침에 {label}", needle in policy, policy[:120])
        page.screenshot(path=f"{SHOTS}/02-privacy-policy.png")
        page.click("#privacyClose")
        page.wait_for_selector("#privacyModal", state="hidden", timeout=5000)

        # ---------- 3. 회원가입 동의 절차 ----------
        page.click("#tabRegister")
        page.wait_for_selector("#registerForm", state="visible", timeout=8000)
        check("회원가입에 만 14세 이상 체크", page.is_visible("#regAge14"))
        check("회원가입에 수집·이용 동의 체크", page.is_visible("#regPrivacy"))
        name_label = page.inner_text("label[for=regName]")
        check("이름 라벨 '이름 (또는 별명)'", "이름 (또는 별명)" in name_label, name_label)
        consent_text = page.inner_text("#regConsent")
        check("가입 화면 동의 요약(항목·목적·기간)",
              all(k in consent_text for k in ["수집 항목", "수집·이용 목적", "회원 탈퇴 시까지"]),
              consent_text[:160])

        page.fill("#regId", TEST_ID)
        page.fill("#regName", "확인용 계정")
        page.fill("#regEmail", TEST_EMAIL)
        page.fill("#regPw", TEST_PW)
        page.fill("#regPw2", TEST_PW)
        page.screenshot(path=f"{SHOTS}/03-register.png")
        page.click("#registerBtn")
        page.wait_for_selector("#registerErr", state="visible", timeout=10000)
        err = page.inner_text("#registerErr")
        check("체크 없이 가입 → 차단", ("14세" in err) or ("동의" in err), err)
        check("체크 없이 가입 시 가입 요청 미전송", not api_calls, str(api_calls))
        page.screenshot(path=f"{SHOTS}/04-register-blocked.png")

        page.check("#regAge14")
        page.check("#regPrivacy")
        page.click("#registerBtn")
        page.wait_for_selector("#list .card", timeout=40000)
        check("동의 후 가입 성공(앱 진입)", not page.is_visible("#gate"), "게이트 유지")
        check("계정 표시", page.inner_text("#whoName") == "확인용 계정", page.inner_text("#whoName"))
        page.screenshot(path=f"{SHOTS}/05-registered.png")

        # ---------- 4. 회원 탈퇴 ----------
        page.click("#btnProfile")
        page.wait_for_selector("#profileModal.on", timeout=8000)
        check("내 정보에 회원 탈퇴 영역", page.is_visible("#delSubmit") and page.is_visible("#delConfirm"))
        page.click("#profilePrivacy")
        page.wait_for_selector("#privacyModal.on", timeout=5000)
        check("앱 내부에서도 처리방침 열람", "개인정보 처리방침" in page.inner_text("#privacyModal"))
        page.screenshot(path=f"{SHOTS}/06-privacy-in-app.png")
        page.click("#privacyClose")
        page.wait_for_selector("#privacyModal", state="hidden", timeout=5000)

        page.fill("#delPw", TEST_PW)
        page.fill("#delConfirm", "아니오")
        page.click("#delSubmit")
        page.wait_for_selector("#delErr", state="visible", timeout=8000)
        check("확인문구 불일치 → 탈퇴 차단", "탈퇴합니다" in page.inner_text("#delErr"),
              page.inner_text("#delErr"))

        page.fill("#delConfirm", "탈퇴합니다")
        page.fill("#delPw", "wrong-pass-0000")
        page.click("#delSubmit")
        page.wait_for_timeout(1500)
        check("현재 비밀번호 틀림 → 탈퇴 차단",
              page.is_visible("#delErr") and "올바르지" in page.inner_text("#delErr"),
              page.inner_text("#delErr") if page.is_visible("#delErr") else "오류 없음")
        page.screenshot(path=f"{SHOTS}/07-delete-blocked.png")

        page.fill("#delPw", TEST_PW)
        page.click("#delSubmit")
        page.wait_for_selector("#gate", state="visible", timeout=30000)
        check("탈퇴 완료 → 로그인 화면", page.is_visible("#gate") and not page.is_visible("#profileModal"))
        check("탈퇴 완료 안내", "탈퇴" in page.inner_text("#loginOk"), page.inner_text("#loginOk"))
        page.screenshot(path=f"{SHOTS}/08-deleted.png")

        page.fill("#loginId", TEST_ID)
        page.fill("#loginPw", TEST_PW)
        page.click("#loginBtn")
        page.wait_for_selector("#loginErr", state="visible", timeout=15000)
        check("탈퇴 계정 재로그인 불가", "올바르지" in page.inner_text("#loginErr"),
              page.inner_text("#loginErr"))

        check("페이지 오류 없음", not errs, " | ".join(errs[:3]))
        ctx.close()
        browser.close()

    # ---------- 5. 탈퇴 계정 이메일 재사용(API) ----------
    st, data = api("POST", "/api/register", {
        "username": TEST_ID + "b", "displayName": "재사용 확인",
        "email": TEST_EMAIL, "password": TEST_PW, "privacyAgreed": True,
    })
    check("탈퇴 계정 이메일로 재가입 → 201", st == 201, f"{st} {data}")
    if st == 201:
        tok = data.get("token")
        st2, d2 = api("DELETE", "/api/me", {"currentPassword": TEST_PW}, token=tok)
        check("재가입 계정 즉시 탈퇴(정리) → 200", st2 == 200, f"{st2} {d2}")

    # ---------- 6. 관리자 사용자 목록 ----------
    if ADMIN_TOKEN:
        st, data = api("GET", "/api/admin/users", token=ADMIN_TOKEN)
        users = data.get("users", [])
        names = [u.get("username") for u in users]
        check("관리자 목록 조회 200", st == 200, str(st))
        check("테스트 계정이 목록에 없음",
              TEST_ID not in names and (TEST_ID + "b") not in names, ",".join(map(str, names)))
        print("운영 계정 목록:", json.dumps(
            [{k: u.get(k) for k in ("username", "displayName", "role", "createdAt")} for u in users],
            ensure_ascii=False), flush=True)
    else:
        print("관리자 토큰이 없어 사용자 목록은 확인하지 못했습니다.", flush=True)

    ok = sum(1 for _, c in results if c)
    print(f"\n=== {ok}/{len(results)} 통과 ===  스크린샷: {SHOTS}", flush=True)
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
