#!/usr/bin/env python3
"""운영(라이브) 검증 — 배포된 앱 + Worker 를 실제 브라우저로 확인한다.

무엇을 하나
  1) 로그인 화면·회원가입(이메일)·아이디 찾기·비밀번호 재설정 화면이 뜨는지
  2) 테스트 계정을 실제로 만들어(이메일 포함) 앱 진입 → 내 정보에 이메일 표시
  3) 아이디 찾기 1회(실제 메일 발송) — Gmail 수신은 따로 확인
  4) 관리자로 로그인해 사용자 목록에서 **테스트 계정을 삭제**(운영 계정 정합성 유지)
  5) 메일이 나가지 않는 경로(없는 계정)로 API 응답 계약만 확인

주의
  - `SKIP_SIGNUP=1`·`SKIP_FIND_ID=1` 로 재실행하면 계정 생성/실메일을 건너뛴다(1회 제한 지키기).
  - 관리자 비밀번호는 환경변수로만 받는다: `RADAR_ADMIN_PW=... python3 test/live-verify.py`
  - 테스트 계정 이메일은 `RADAR_TEST_EMAIL` 로 준다(기본값 없음).

실행
  export LD_LIBRARY_PATH=/workspace/work/tools/pwlibs
  RADAR_ADMIN_PW=... RADAR_TEST_EMAIL=you@example.com python3 test/live-verify.py
"""
import json
import os
import re
import sys
import time
import urllib.request

import requests
from playwright.sync_api import sync_playwright

APP = os.environ.get("RADAR_APP_URL", "https://ktmc-info-radar.pages.dev")
API = os.environ.get("RADAR_API_URL", "https://kmtca-radar-api.rickynas7.workers.dev")
SHOTS = os.environ.get("RADAR_SHOTS", "/workspace/evidence/kmtca-radar-live")
ADMIN_ID = os.environ.get("RADAR_ADMIN_ID", "nas7")
ADMIN_PW = os.environ["RADAR_ADMIN_PW"]
TEST_ID = os.environ.get("RADAR_TEST_ID", "verify1129")
TEST_EMAIL = os.environ["RADAR_TEST_EMAIL"]
SKIP_SIGNUP = os.environ.get("SKIP_SIGNUP") == "1"   # 계정이 이미 만들어졌으면 로그인만
SKIP_FIND_ID = os.environ.get("SKIP_FIND_ID") == "1"  # 실제 메일 1통만 보내기 위해 재실행 시 생략

os.makedirs(SHOTS, exist_ok=True)
results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("✔ " if cond else "✘ ") + name + ("" if cond or not detail else f"  →  {detail}"), flush=True)


def api(method, path, body=None):
    r = requests.request(method, API + path, json=body, timeout=30)
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        data = {}
    return r.status_code, data


def main():
    # ---------- 0. API 기본 상태 ----------
    st, health = api("GET", "/api/health")
    check("health 200", st == 200, str(st))
    check("메일 발송 설정됨(webhook)", (health.get("mail") or {}).get("configured") is True,
          json.dumps(health.get("mail"), ensure_ascii=False))
    check("PBKDF2 5000 유지", (health.get("passwordHashing") or {}).get("iterations") == 5000,
          str(health.get("passwordHashing")))
    check("공고 데이터 유지(2,119)", (health.get("data") or {}).get("notices") == 2119,
          str(health.get("data")))

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1280, "height": 900}, locale="ko-KR")
        page = ctx.new_page()
        errs = []
        page.on("pageerror", lambda e: errs.append(str(e)))
        page.on("dialog", lambda d: d.accept())

        # ---------- 1. 로그인 화면 ----------
        page.goto(APP + "/", wait_until="domcontentloaded")
        page.wait_for_selector("#gate", state="visible", timeout=30000)
        check("라이브 로그인 게이트 표시", page.is_visible("#gate"))
        check("아이디 찾기 링크 노출", page.is_visible("#lnkFindId"))
        check("비밀번호 재설정 링크 노출", page.is_visible("#lnkForgotPw"))
        page.screenshot(path=f"{SHOTS}/01-login-live.png")

        # ---------- 2. 회원가입(이메일 포함) ----------
        page.click("#tabRegister")
        page.wait_for_selector("#registerForm", state="visible")
        check("회원가입 폼에 이메일 입력란", page.is_visible("#regEmail"))
        page.screenshot(path=f"{SHOTS}/02-register-live.png")
        if SKIP_SIGNUP:
            print("· 회원가입은 이전 실행에서 확인됨 → 기존 테스트 계정으로 로그인", flush=True)
            page.click("#tabLogin")
            page.fill("#loginId", TEST_ID)
            page.fill("#loginPw", "verify-pass-1234")
            page.click("#loginBtn")
        else:
            page.fill("#regId", TEST_ID)
            page.fill("#regName", "검증계정")
            page.fill("#regEmail", TEST_EMAIL)
            page.fill("#regPw", "verify-pass-1234")
            page.fill("#regPw2", "verify-pass-1234")
            page.click("#registerBtn")
        page.wait_for_selector("#list .card", timeout=45000)
        if not SKIP_SIGNUP:
            check("이메일 포함 회원가입 성공 → 앱 진입", not page.is_visible("#gate"))
        check("로그인 후 공고 카드 렌더", page.locator("#list .card").count() > 0,
              str(page.locator("#list .card").count()))
        check("계정 표시", page.inner_text("#whoName") == "검증계정", page.inner_text("#whoName"))
        page.screenshot(path=f"{SHOTS}/03-signup-dashboard.png")

        # ---------- 3. 내 정보 수정 — 이메일 ----------
        page.click("#btnProfile")
        page.wait_for_selector("#profileModal.on", timeout=10000)
        check("내 정보에 이메일 표시", page.input_value("#pfEmail") == TEST_EMAIL,
              page.input_value("#pfEmail"))
        page.screenshot(path=f"{SHOTS}/04-profile-email-live.png")
        page.click("#profileClose")

        # ---------- 4. 아이디 찾기 (실제 메일 1통) ----------
        page.click("#btnLogout")
        page.wait_for_selector("#gate", state="visible", timeout=30000)
        page.click("#lnkFindId")
        page.wait_for_selector("#recoverView", state="visible")
        check("아이디 찾기 화면 전환", page.is_visible("#findIdForm"))
        page.fill("#findEmail", TEST_EMAIL)
        page.screenshot(path=f"{SHOTS}/05-find-id-live.png")
        if SKIP_FIND_ID:
            print("· 실제 메일 발송은 이전 실행에서 1회 확인됨(Gmail 수신 확인) → 재발송 생략", flush=True)
        else:
            page.click("#findIdBtn")
            page.wait_for_selector("#findIdOk", state="visible", timeout=30000)
            check("아이디 찾기 응답(안내 문구)", "아이디 안내 메일" in page.inner_text("#findIdOk"),
                  page.inner_text("#findIdOk"))
            page.screenshot(path=f"{SHOTS}/06-find-id-sent.png")

        # ---------- 5. 비밀번호 재설정 화면 (실메일 나가지 않도록 없는 계정으로 API만) ----------
        page.click("#recoverBack")
        page.wait_for_selector("#loginForm", state="visible")
        page.click("#lnkForgotPw")
        page.wait_for_selector("#forgotForm", state="visible")
        check("비밀번호 재설정 1단계 화면", page.is_visible("#forgotId") and page.is_visible("#forgotEmail"))
        page.screenshot(path=f"{SHOTS}/07-forgot-live.png")
        page.click("#recoverBack")
        page.wait_for_selector("#loginForm", state="visible", timeout=10000)

        # ---------- 6. 관리자 로그인 → 사용자 관리 → 테스트 계정 삭제 ----------
        page.fill("#loginId", ADMIN_ID)
        page.fill("#loginPw", ADMIN_PW)
        page.click("#loginBtn")
        page.wait_for_selector("#list .card", timeout=45000)
        check("관리자 로그인", page.is_visible("#btnAdminUsers") and page.inner_text("#whoName") == "나종철",
              page.inner_text("#whoName") if page.is_visible("#whoName") else "?")
        page.click("#btnAdminUsers")
        page.wait_for_selector("#usersModal.on", timeout=10000)
        page.wait_for_selector(f'#usersBody [data-edit="{TEST_ID}"]', timeout=20000)
        body = page.inner_text("#usersBody")
        check("관리자 목록에 새 계정·이메일 표시", TEST_EMAIL in body, body[:300])
        check("이메일 없는 기존 계정 안내", "이메일 없음" in body)
        page.screenshot(path=f"{SHOTS}/08-admin-users-live.png")
        page.click(f'#usersBody [data-del="{TEST_ID}"]')
        page.wait_for_timeout(2500)
        check("테스트 계정 삭제", TEST_ID not in page.inner_text("#usersBody"),
              page.inner_text("#usersBody")[:300])
        page.screenshot(path=f"{SHOTS}/09-admin-after-delete.png")
        page.click("#usersClose")
        page.click("#btnLogout")
        page.wait_for_selector("#gate", state="visible", timeout=30000)
        check("로그아웃 후 게이트", page.is_visible("#gate"))
        check("콘솔/페이지 오류 없음", not errs, " | ".join(errs[:3]))
        ctx.close()

        # ---------- 7. 모바일 ----------
        mctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2,
                                   is_mobile=True, has_touch=True, locale="ko-KR")
        m = mctx.new_page()
        m.goto(APP + "/", wait_until="domcontentloaded")
        m.wait_for_selector("#gate", state="visible", timeout=30000)
        check("모바일: 복구 링크 노출", m.is_visible("#lnkFindId") and m.is_visible("#lnkForgotPw"))
        m.screenshot(path=f"{SHOTS}/10-mobile-login-live.png")
        m.click("#lnkForgotPw")
        m.wait_for_selector("#recoverView", state="visible")
        check("모바일: 복구 화면 가로 스크롤 없음",
              m.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 1"),
              str(m.evaluate("() => [document.documentElement.scrollWidth, window.innerWidth]")))
        m.screenshot(path=f"{SHOTS}/11-mobile-recover-live.png")
        mctx.close()
        browser.close()

    # ---------- 8. API 계약 (메일 나가지 않는 경로) ----------
    st, d = api("POST", "/api/find-id", {"email": "no-such-user-1129@example.com"})
    check("find-id: 없는 이메일 → 200 동일 문구", st == 200 and d.get("message") == "등록된 이메일이라면 아이디 안내 메일을 보냈습니다.",
          f"{st} {d}")
    st, d = api("POST", "/api/forgot-password", {"username": "verify1129", "email": TEST_EMAIL})
    check("forgot-password: 삭제된 계정 → 200 동일 문구(메일 없음)", st == 200 and "인증코드" in str(d.get("message")), f"{st} {d}")
    st, d = api("POST", "/api/reset-password", {"username": "verify1129", "code": "123456", "newPassword": "whatever-1234"})
    check("reset-password: 잘못된 코드 → 400", st == 400 and d.get("error") == "reset_code_invalid", f"{st} {d}")
    st, d = api("GET", "/api/_mail/outbox")
    check("운영에서는 테스트 아웃박스 비공개(404)", st == 404, f"{st} {d}")

    ok = sum(1 for _, c in results if c)
    print(f"\n=== {ok}/{len(results)} 통과 ===  스크린샷: {SHOTS}", flush=True)
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
