#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""index.html 동작 검증 + 미리보기 스크린샷 생성 (Playwright).

  python3 verify.py            # 로컬 서버를 띄워 검증하고 preview.png 생성
"""
import asyncio, os, sys, threading, http.server, socketserver, functools, json

from playwright.async_api import async_playwright

BASE = os.path.dirname(os.path.abspath(__file__))
PORT = 8766


class ReuseServer(socketserver.TCPServer):
    allow_reuse_address = True


def serve():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=BASE)
    httpd = ReuseServer(("127.0.0.1", PORT), handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd


async def main():
    httpd = serve()
    errors, results = [], []
    async with async_playwright() as p:
        browser = await p.chromium.launch()

        # ---------- 데스크톱 ----------
        ctx = await browser.new_context(viewport={"width": 1440, "height": 980},
                                        device_scale_factor=2)
        page = await ctx.new_page()
        page.on("console", lambda m: errors.append(f"[console:{m.type}] {m.text}")
                if m.type in ("error",) else None)
        page.on("pageerror", lambda e: errors.append(f"[pageerror] {e}"))
        await page.goto(f"http://127.0.0.1:{PORT}/index.html", wait_until="load")
        await page.wait_for_selector(".card", timeout=15000)
        await page.wait_for_timeout(600)

        total = await page.eval_on_selector_all(".card", "els => els.length")
        stat = await page.inner_text("#dash")
        meta = await page.inner_text("#resultMeta")
        results.append(f"데스크톱 카드 {total}개 / {meta.replace(chr(10),' ')}")
        results.append("대시보드: " + " ".join(stat.split()))

        await page.screenshot(path=os.path.join(BASE, "preview-desktop.png"), full_page=False)

        # 검색
        await page.fill("#q", "스마트공장")
        await page.wait_for_timeout(400)
        n_search = await page.eval_on_selector_all(".card", "els => els.length")
        results.append(f"검색 '스마트공장' → {n_search}건")
        await page.fill("#q", "")
        await page.wait_for_timeout(300)

        # 필터: 전문가 풀
        await page.click('.chip[data-filter="expert"]')
        await page.wait_for_timeout(400)
        n_expert = await page.eval_on_selector_all(".card", "els => els.length")
        expert_titles = await page.eval_on_selector_all(".card h3", "els => els.map(e => e.textContent)")
        has_kised = any("예비위원단" in t for t in expert_titles)
        results.append(f"전문가 풀 필터 → {n_expert}건 · 창진원 예비위원단 {'확인' if has_kised else '없음'}")
        await page.screenshot(path=os.path.join(BASE, "preview-expert.png"))

        # 필터: 수행기관·법인
        await page.click('.chip[data-filter="corp"]')
        await page.wait_for_timeout(400)
        n_corp = await page.eval_on_selector_all(".card", "els => els.length")
        corp_titles = await page.eval_on_selector_all(".card h3", "els => els.map(e => e.textContent)")
        has_nipa = any("종합관리센터 운영기관" in t for t in corp_titles)
        has_copyright = any("수행기관 모집" in t for t in corp_titles)
        results.append(f"수행기관·법인 필터 → {n_corp}건 · NIPA 운영기관 {'확인' if has_nipa else '없음'}"
                       f" · 저작권보호원 수행기관 {'확인' if has_copyright else '없음'}")
        await page.screenshot(path=os.path.join(BASE, "preview-corp.png"))

        # 필터: 상시·날짜미상 (마감일 미확인 공고 분리 확인)
        expect_all = await page.evaluate("""() => {
          const d = window.RADAR_DATA; const t = d.meta.today;
          const ns = d.notices.filter(n => !n.closed && n.applyEnd && n.applyEnd >= t);
          const u  = d.notices.filter(n => !n.closed && !n.applyEnd);
          const old = d.notices.filter(n => n.closed && (n.applyEnd || n.postedAt || '') < '2026-01-01');
          const expertNoDate = ns.filter(n => (n.nature||[]).includes('전문가모집')).length;
          return {dated: ns.length, undated: u.length, oldClosed: old.length, expertDated: expertNoDate};
        }""")
        await page.click('.chip[data-filter="all"]')
        await page.wait_for_timeout(300)
        all_meta = await page.inner_text("#resultMeta")
        await page.click('.chip[data-filter="nodate"]')
        await page.wait_for_timeout(400)
        nodate_meta = await page.inner_text("#resultMeta")
        n_nodate = await page.eval_on_selector_all(".card", "els => els.length")
        results.append(f"기본 목록 {all_meta.split('건')[0].strip()} / 데이터 기대 {expect_all['dated']}건")
        results.append(f"상시·날짜미상 {nodate_meta.split('건')[0].strip()} (카드 {n_nodate}개) / 기대 {expect_all['undated']}건")
        results.append(f"2024~2025년 마감 공고 잔존 {expect_all['oldClosed']}건 (0이어야 정상)")
        await page.screenshot(path=os.path.join(BASE, "preview-nodate.png"))

        # 상세 열기 + 체크리스트 (제출서류가 추출된 공고 — 창진원 예비위원단)
        await page.click('.chip[data-filter="all"]')
        await page.fill("#q", "예비위원단")
        await page.wait_for_timeout(400)
        opened = False
        for i in range(8):
            cards = await page.query_selector_all(".card")
            if i >= len(cards):
                break
            await cards[i].click()
            await page.wait_for_selector(".sheet.on", timeout=5000)
            await page.wait_for_timeout(600)
            n_docs = await page.eval_on_selector_all("#sheetBody input[data-doc]", "e => e.length")
            if n_docs:
                opened = True
                break
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(250)
        title = await page.inner_text("#sheetTitle")
        blocks = await page.eval_on_selector_all("#sheetBody .block", "e => e.length")
        results.append(f"상세 열림: {title[:44]} · 블록 {blocks}개")
        if opened:
            await page.click("#sheetBody input[data-doc]")
            await page.wait_for_timeout(300)
            n_docs = await page.eval_on_selector_all("#sheetBody input[data-doc]", "e => e.length")
            checked = await page.eval_on_selector_all("#sheetBody input[data-doc]:checked", "e => e.length")
            results.append(f"체크리스트 {n_docs}개 중 {checked}개 체크")
            await page.screenshot(path=os.path.join(BASE, "preview-detail.png"))
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(200)
            await page.reload(wait_until="load")
            await page.wait_for_selector(".card", timeout=15000)
            await page.fill("#q", "예비위원단")
            await page.wait_for_timeout(400)
            await page.click(".card")
            await page.wait_for_selector(".sheet.on", timeout=5000)
            await page.wait_for_timeout(400)
            persist = await page.eval_on_selector_all("#sheetBody input[data-doc]:checked", "e => e.length")
            results.append(f"새로고침 후 체크 유지: {persist}개 (localStorage)")
            await page.screenshot(path=os.path.join(BASE, "preview-detail.png"))
            await page.keyboard.press("Escape")
        else:
            results.append("제출서류가 추출된 공고를 첫 8건에서 찾지 못함")
            await page.keyboard.press("Escape")
        await page.fill("#q", "")
        await page.wait_for_timeout(300)

        # 탭: 내 서류함 / 추천 교육
        await page.click('.tabs button[data-tab="docs"]')
        await page.wait_for_timeout(400)
        results.append("내 서류함 렌더 OK: " + (await page.inner_text("#panel-docs")).split("\n")[0])
        await page.click('.tabs button[data-tab="edu"]')
        await page.wait_for_timeout(400)
        n_edu = await page.eval_on_selector_all(".edu-item", "els => els.length")
        results.append(f"추천 교육 카드 {n_edu}개")
        await page.screenshot(path=os.path.join(BASE, "preview-edu.png"))

        # 데이터 정보 모달
        await page.click('.tabs button[data-tab="notices"]')
        await page.click("#btnInfo")
        await page.wait_for_timeout(300)
        results.append("데이터 정보 모달 OK" if await page.is_visible("#infoModal.on") else "모달 실패")
        await page.keyboard.press("Escape")
        await ctx.close()

        # ---------- 모바일 (갤럭시 Z Fold6 외부 390px) ----------
        m = await browser.new_context(viewport={"width": 390, "height": 844},
                                      device_scale_factor=3, is_mobile=True, has_touch=True)
        mp = await m.new_page()
        mp.on("pageerror", lambda e: errors.append(f"[mobile pageerror] {e}"))
        await mp.goto(f"http://127.0.0.1:{PORT}/index.html", wait_until="load")
        await mp.wait_for_selector(".card", timeout=15000)
        await mp.wait_for_timeout(600)
        await mp.screenshot(path=os.path.join(BASE, "preview-mobile.png"))
        # 상세는 4대 정보가 채워진 공고로 (모바일 화면 확인)
        await mp.fill("#q", "예비위원단")
        await mp.wait_for_timeout(500)
        await mp.locator(".card h3").first.tap()
        await mp.wait_for_selector(".sheet.on", timeout=5000)
        await mp.wait_for_timeout(700)
        await mp.screenshot(path=os.path.join(BASE, "preview-mobile-detail.png"))
        await m.close()

        # ---------- file:// 로 열어도 동작하는지 (data.js 내장) ----------
        f = await browser.new_context(viewport={"width": 1280, "height": 900})
        fp = await f.new_page()
        fp.on("pageerror", lambda e: errors.append(f"[file pageerror] {e}"))
        await fp.goto("file://" + os.path.join(BASE, "index.html"), wait_until="load")
        await fp.wait_for_selector(".card", timeout=15000)
        n_file = await fp.eval_on_selector_all(".card", "els => els.length")
        results.append(f"file:// 직접 열기 → 카드 {n_file}개 (CORS 없이 동작)")
        await f.close()

        await browser.close()
    httpd.shutdown()

    print("\n".join("· " + r for r in results))
    print("\n콘솔/페이지 에러:", len(errors))
    for e in errors:
        print("  ", e)

    # ---------- 미리보기 합성 ----------
    try:
        from PIL import Image, ImageDraw
        try:
            _meta = json.load(open(os.path.join(BASE, "data", "meta.json"), encoding="utf-8"))
            total_n = _meta.get("stats", {}).get("total", 0)
        except Exception:
            total_n = 0
        desk = Image.open(os.path.join(BASE, "preview-desktop.png")).convert("RGB")
        mob = Image.open(os.path.join(BASE, "preview-mobile.png")).convert("RGB")
        mobd = Image.open(os.path.join(BASE, "preview-mobile-detail.png")).convert("RGB")
        H = 900
        desk = desk.resize((int(desk.width * H / desk.height), H))
        mh = H
        mob = mob.resize((int(mob.width * mh / mob.height), mh))
        mobd = mobd.resize((int(mobd.width * mh / mobd.height), mh))
        pad, gap = 24, 20
        W = pad * 2 + desk.width + gap + mob.width + gap + mobd.width
        canvas = Image.new("RGB", (W, H + pad * 2 + 52), (244, 246, 250))
        d = ImageDraw.Draw(canvas)
        d.text((pad, 10), "KMTCA Radar  |  desktop 1440px  /  Galaxy Z Fold6 390px  /  notice detail",
               fill=(15, 23, 42))
        d.text((pad, 24), f"{total_n:,} real notices - Bizinfo / K-Startup / SBiz24 / KMTCA / NIPA·NIA·KISA·TIPA·KIBO ...", fill=(100, 116, 139))
        x = pad
        for im, label in ((desk, "desktop"), (mob, "mobile"), (mobd, "detail")):
            canvas.paste(im, (x, pad + 44))
            x += im.width + gap
        canvas.save(os.path.join(BASE, "preview.png"), optimize=True)
        print(f"preview.png 저장 ({canvas.width}x{canvas.height})")
    except Exception as e:
        print("미리보기 합성 실패:", e)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
