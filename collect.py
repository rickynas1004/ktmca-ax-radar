#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
경영지도사 · AX 공고 레이더 — 실데이터 수집기
================================================

수집원 (모두 비로그인 공개)
  1) 한국경영기술지도사회(kmtca.or.kr)  ?p=23 컨설팅 공지 / ?p=28 교육공지
     / ?p=198 법정교육공지 / ?p=128 협회공지  → HTML 게시판 + 상세(첨부 PDF·HWP)
  2) K-Startup(k-startup.go.kr)  공개 RSS + 상세 HTML
  3) 소상공인24(sbiz24.kr)  비로그인 JSON API (POST + 헤더 Origin-Method: GET)
  4) 기업마당(bizinfo.go.kr)  전체 목록 엑셀 + 상세 HTML + 첨부(HWPX/PDF) 본문 추출
  5) 과기정통부·중기부 산하기관 게시판 (NIPA·NIA·KISA·KDATA·TIPA·비즈니스지원단·KIBO·
     KODMA·협력재단·특구진흥재단·서울경제진흥원)
  6) 테크노파크(TP) — 경기TP(gtp.or.kr·pms.gtp.or.kr)·서울TP·인천TP·충남TP·부산TP
     사업공고·입찰공고·전문인력 모집공고 게시판
  7) 나라장터(G2B) 용역 입찰공고 — 공공데이터포털 조달청 입찰공고정보서비스
     (15129394 · getBidPblancListInfoServc02, 최근 7일). 인증키는 환경변수
     G2B_API_KEY 또는 .g2b_key(git 제외). 경영·컨설팅·정책연구·평가·교육·
     마케팅·AI·DX·데이터·정보화(ISP)·스마트공장 쪽만 추려 담는다.

산출물
  data/notices.json     공고 원본 정제 데이터
  data/educations.json  실제 교육·양성과정 데이터 (공고와 매칭)
  data/meta.json        수집 통계·출처·수집시각
  data.js               index.html 이 파일:// 로 열려도 동작하도록 내장한 사본

사용
  python3 collect.py              # 전체 수집 (상세·첨부 포함)
  python3 collect.py --fast       # 목록만 (상세 생략, 빠른 확인)
  python3 collect.py --refresh    # 캐시 무시하고 새로 받기(나라장터 API 포함)
  python3 collect.py --no-g2b     # 나라장터(G2B) 용역 입찰만 빼고 수집
  python3 collect.py --g2b-days 14  # 나라장터 조회 기간을 14일로

주의
  - 마감일은 구조화 필드(엑셀/API/본문 신청기간)만 신뢰한다. 없으면 추정하지 않고
    "상시 / 예산소진시 / 원문 확인" 처럼 원문 표현을 그대로 남긴다.
  - 각 공고에 원문 URL 을 반드시 보존한다. (공공저작물 출처표시)
  - 요청 간 지연을 두어 기관 서버에 부담을 주지 않는다.
"""

from __future__ import annotations

import argparse
import html
import io
import json
import os
import re
import sys
import time
import zipfile
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests

try:  # 선택 의존성
    import fitz  # PyMuPDF
except Exception:  # pragma: no cover
    fitz = None

try:
    import openpyxl
except Exception:  # pragma: no cover
    openpyxl = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
CACHE_DIR = os.path.join(DATA_DIR, "cache")
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(CACHE_DIR, exist_ok=True)

TODAY = date.today()
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9"}
SESSION = requests.Session()
SESSION.headers.update(HEADERS)

REFRESH = False
VERBOSE = True
WRITE_DATA_JS = True   # --no-data-js 로 끄면 data.js 를 만들지 않는다(인증 모드 전환 후 공개 사본 차단)
START_TS = time.time()
TIME_BUDGET = int(os.environ.get("RADAR_BUDGET", "900"))   # 초. 남은 시간이 없으면 새 상세 수집을 멈추고 지금까지 모은 것으로 저장한다.
# 2026-11-29: TP 6개 수집원이 늘어 기본 예산을 260→900초로 늘렸다(콜드 실행 기준 약 6~8분).


# ----------------------------------------------------------------------------
# 유틸
# ----------------------------------------------------------------------------
def over_budget() -> bool:
    return (time.time() - START_TS) > TIME_BUDGET


def log(msg: str) -> None:
    if VERBOSE:
        print(msg, flush=True)


def _stable_key(s: str) -> str:
    """실행마다 달라지는 hash() 대신 고정된 짧은 키 (캐시 재사용)."""
    import hashlib
    return hashlib.md5((s or "").encode("utf-8")).hexdigest()[:10]


def cache_path(key: str, ext: str = "html") -> str:
    safe = re.sub(r"[^0-9A-Za-z._-]+", "_", key)[:150]
    return os.path.join(CACHE_DIR, f"{safe}.{ext}")


def http_get(url: str, *, cache_key: Optional[str] = None, ext: str = "html",
             timeout: int = 30, binary: bool = False, allow_404: bool = True,
             verify: bool = True):
    """캐시 지원 GET. 반환: bytes | str | None

    verify=False 는 공개 게시판의 인증서 체인이 requests 와 맞지 않는 기관
    (한국데이터산업진흥원)에만 쓴다. 로그인·개인정보가 없는 읽기 전용 요청이다.
    """
    if cache_key:
        p = cache_path(cache_key, ext)
        if os.path.exists(p) and not REFRESH:
            data = open(p, "rb").read()
            return data if binary else data.decode("utf-8", "replace")
    try:
        if verify:
            r = SESSION.get(url, timeout=timeout, headers={"Referer": url})
        else:
            import urllib3
            urllib3.disable_warnings()
            r = SESSION.get(url, timeout=timeout, headers={"Referer": url}, verify=False)
        if r.status_code != 200:
            if allow_404:
                return None
            r.raise_for_status()
        content = r.content
    except Exception as e:  # 네트워크/차단
        if cache_key and os.path.exists(cache_path(cache_key, ext)):
            return (open(cache_path(cache_key, ext), "rb").read() if binary
                    else open(cache_path(cache_key, ext), encoding="utf-8", errors="replace").read())
        log(f"    ! GET 실패 {url} :: {e}")
        return None
    if cache_key:
        with open(cache_path(cache_key, ext), "wb") as f:
            f.write(content)
    return content if binary else content.decode("utf-8", "replace")


def strip_tags(s: str) -> str:
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s or "")
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)</(p|div|li|tr|h\d|td|th)>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = s.replace("\u0001", " ").replace("\xa0", " ").replace("\u200b", "")
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


def norm_text(s: str) -> str:
    s = (s or "").replace("\u0001", " ")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def smart_date(s: Optional[str]) -> Optional[str]:
    """'2026-11-25', '2026.11.25', '2026. 11. 25.(수)', '20261125' → 'YYYY-MM-DD'"""
    if not s:
        return None
    m = re.search(r"(20\d{2})\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})", str(s))
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = re.search(r"(20\d{2})(\d{2})(\d{2})", str(s))
        if not m:
            return None
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


def dday(end_iso: Optional[str]) -> Optional[int]:
    if not end_iso:
        return None
    try:
        return (date.fromisoformat(end_iso) - TODAY).days
    except ValueError:
        return None


def shorten(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", (s or "")).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


# ----------------------------------------------------------------------------
# 마감일 파싱 (본문 접수기간 · 제목 (~11.3 마감) · 11/24 마감)
# ----------------------------------------------------------------------------
# 2026. 11. 18. / 2026-11-18 / 2026년 11월 18일 / '26. 11. 11. / 11. 13. / 11/24
_DEADLINE_TOKEN_RE = re.compile(
    r"(?P<fy>20\d{2})\s*[.\-/년]\s*(?P<fm>\d{1,2})\s*[.\-/월]\s*(?P<fd>\d{1,2})"
    r"|['’‘`]\s*(?P<sy>\d{2})\s*[.\-/]\s*(?P<sm>\d{1,2})\s*[.\-/]\s*(?P<sd>\d{1,2})"
    r"|(?<![\d.])(?P<mm>\d{1,2})\s*[.\-/월]+\s*(?P<md>\d{1,2})(?![\d])"
)

# 접수기간·모집기간 처럼 '신청을 받는 기간'을 가리키는 표제만 본다.
PERIOD_LABEL_RE = re.compile(
    r"(?:접수|신청|모집|공모|응모|제출|등록|참가)"
    r"[^\n:：]{0,10}?(?:기간|일정|기한|마감일)"
)
# 제목에 붙는 마감 표시 (~11.3 마감 / 11/24 마감 / ~5.16(목), 16시까지)
TITLE_DEADLINE_MARK_RE = re.compile(r"[~∼〜]|마감|까지|D-\s*\d")


def _resolve_ymd(y: int, m: int, d: int, ref: date) -> Optional[str]:
    try:
        cand = date(y, m, d)
    except ValueError:
        return None
    return cand.isoformat()


def _relative_ymd(m: int, d: int, ref: date) -> Optional[str]:
    """연도가 없는 '11.16'·'11/24' → 기준일(등록일)의 해로 보고, 60일 넘게
    과거면 연말·연초 표기를 감안해 다음 해로 넘긴다."""
    if not (1 <= m <= 12 and 1 <= d <= 31):
        return None
    try:
        cand = date(ref.year, m, d)
    except ValueError:
        return None
    if cand < ref - timedelta(days=60):
        try:
            cand = date(ref.year + 1, m, d)
        except ValueError:
            return None
    return cand.isoformat()


def dates_in_text(s: str, ref: Optional[date] = None) -> List[str]:
    """문자열에서 날짜를 등장 순서대로 뽑아 ISO 로 돌려준다."""
    if not s:
        return []
    ref = ref or TODAY
    out: List[str] = []
    for m in _DEADLINE_TOKEN_RE.finditer(s):
        val: Optional[str] = None
        if m.group("fy"):
            val = _resolve_ymd(int(m.group("fy")), int(m.group("fm")), int(m.group("fd")), ref)
        elif m.group("sy"):
            val = _resolve_ymd(2000 + int(m.group("sy")), int(m.group("sm")), int(m.group("sd")), ref)
        else:
            val = _relative_ymd(int(m.group("mm")), int(m.group("md")), ref)
        if val and (not out or out[-1] != val):
            out.append(val)
    return out


def parse_period_text(text: str, ref_iso: Optional[str] = None) -> Tuple[Optional[str], Optional[str], str]:
    """본문에서 '접수기간 : 2026. 11. 11. ~ 2026. 11. 24. 18:00' 같은 줄을 찾아
    (시작일, 마감일, 원문표기) 를 돌려준다."""
    if not text:
        return None, None, ""
    try:
        ref = date.fromisoformat(ref_iso) if ref_iso else TODAY
    except ValueError:
        ref = TODAY
    for m in PERIOD_LABEL_RE.finditer(text):
        seg = text[m.end(): m.end() + 200]
        seg = seg.split("\n")[0]
        lead = seg.lstrip(" :：-~∼〜•□*()[]\u3000")
        # 표제 바로 뒤에 날짜가 와야 한다 ('신청 마감일인 2026. 11. 3. 기준 …' 같은 문장 제외)
        if not re.match(r"(?:20\d{2}|['’‘`]\s*\d{2}|\d{1,2}\s*[.\-/월])", lead):
            continue
        ds = dates_in_text(lead, ref)
        if not ds:
            continue
        seg = lead
        raw = re.sub(r"\s+", " ", seg).strip(" :：-~∼•□*")
        if len(ds) == 1 and re.search(r"부터", seg) and not re.search(r"[~∼〜]", seg):
            # '2026. 11. 11.(수)부터 별도 마감 안내 시까지' — 날짜가 시작일일 뿐인 경우
            return ds[0], None, shorten(raw, 80)
        if len(ds) == 1 and re.search(r"(상시|수시|별도\s*마감|모집\s*완료|예산\s*소진|차수별)", seg):
            return None, None, shorten(raw, 80)
        start = ds[0] if len(ds) >= 2 else None
        return start, ds[-1], shorten(raw, 80)
    return None, None, ""


def title_deadline(title: str, ref_iso: Optional[str] = None) -> Optional[str]:
    """제목의 '(~11.3 마감)'·'(11/24 마감)'·'(~26.12.31)' 에서 마감일만."""
    if not title:
        return None
    try:
        ref = date.fromisoformat(ref_iso) if ref_iso else TODAY
    except ValueError:
        ref = TODAY
    # '~26.12.31' 처럼 연도를 두 자리로 줄인 표기 (테크노파크 게시판에서 흔함)
    m2 = re.search(r"[~∼〜]\s*(\d{2})\s*[.\-/]\s*(\d{1,2})\s*[.\-/]\s*(\d{1,2})(?![\d])", title)
    if m2:
        val = _resolve_ymd(2000 + int(m2.group(1)), int(m2.group(2)), int(m2.group(3)), ref)
        if val:
            return val
    if not TITLE_DEADLINE_MARK_RE.search(title):
        return None
    ds = dates_in_text(title, ref)
    return ds[-1] if ds else None


def resolve_deadline(rec: Dict[str, Any], body_text: str = "") -> None:
    """구조화된 마감일이 없을 때 본문 접수기간 → 제목 표기 순으로 채운다.
    마감일이 없어도 원문 표기(deadlineText)는 남긴다."""
    if rec.get("applyEnd"):
        return
    ref = rec.get("postedAt") or TODAY.isoformat()
    text = body_text or rec.get("deadlineText") or ""
    start, end, raw = parse_period_text(text, ref)
    if not end and not start and rec.get("deadlineText"):
        s2, e2, r2 = parse_period_text(rec["deadlineText"], ref)
        start, end, raw = s2 or start, e2, r2 or raw
    if raw:
        rec["deadlineText"] = raw if len(raw) <= 80 else shorten(raw, 80)
    if not end:
        end = title_deadline(rec.get("title") or "", ref)
        if end and not raw:
            tm = re.search(r"[\(\[]?\s*[~∼]?\s*\d{1,2}\s*[.\-/]+\s*\d{1,2}.{0,16}?(?:까지|마감)",
                           rec.get("title") or "")
            if tm:
                rec["deadlineText"] = tm.group(0).strip("()[] ")
    if not end:
        return
    if rec.get("postedAt") and end < (date.fromisoformat(rec["postedAt"]) - timedelta(days=400)).isoformat():
        return    # 등록일보다 1년 이상 앞선 날짜는 오탐으로 본다
    rec["applyEnd"] = end
    if start and not rec.get("applyStart"):
        rec["applyStart"] = start


# ----------------------------------------------------------------------------
# 본문 구획 분리 (자격요건·제출서류·사업개요·마감)
# ----------------------------------------------------------------------------
SECTION_ALIASES: Dict[str, List[str]] = {
    "개요": ["사업개요", "사업 목적", "사업목적", "지원내용", "지원 내용", "사업소개",
             "모집요강", "행사개요", "사업안내", "지원혜택", "지원 혜택", "지원규모"],
    "자격": ["신청자격", "지원자격", "자격요건", "자격 요건", "참가자격", "응모자격",
             "신청대상", "지원대상", "모집대상", "참여대상", "응모대상", "지원 대상",
             "신청 대상", "모집 대상", "참가대상", "자격기준", "지원조건"],
    "서류": ["제출서류", "신청서류", "구비서류", "제출 서류", "첨부서류", "제출물"],
    "마감": ["접수기간", "신청기간", "모집기간", "공모기간", "접수 기간", "신청 기간",
             "모집 기간", "공모 기간", "접수일정", "모집일정"],
    "방법": ["신청방법", "접수방법", "신청 방법", "접수 방법", "제출방법", "응모방법"],
    "절차": ["선정절차", "평가방법", "심사기준", "선정 기준", "평가 방법", "추진절차",
             "선정방법", "심사절차"],
    "문의": ["문의처", "문의", "담당자", "연락처"],
    "기타": ["유의사항", "기타사항", "참고사항", "기타", "안내사항", "주의사항"],
}

# 모든 구획 제목(다른 구획의 시작을 끊는 데 사용)
ALL_HEADERS: List[str] = sorted({a for v in SECTION_ALIASES.values() for a in v},
                                key=len, reverse=True)


def _clean_header(line: str) -> str:
    s = line.strip()
    s = re.sub(r"^[\s\-–—•·○●◎◇◆□■ㅇㅁ▶▷※\*\<\>\[\]\(\)0-9①-⑩\.\)]{0,8}", "", s)
    s = re.sub(r"^[0-9]{1,2}[\-\.\)]\s*", "", s)
    s = s.replace(" ", "")
    return s


PARTICLES = ("은", "는", "이", "가", "을", "를", "에", "의", ":", "：")


def match_header_line(line: str) -> Optional[Tuple[str, str]]:
    """'제출서류', '- (자격요건) 경력 3년 이상' 처럼 제목과 내용이 한 줄에 붙은 경우도 분리."""
    if not line:
        return None
    raw = re.sub(r"^[\-\*•·○ㅇ□▶▷※\s]+", "", line.strip())
    raw = re.sub(r"^\d{1,2}[\.\)]\s*", "", raw)
    if len(raw) > 60:
        return None
    m = re.match(r"^[\(\[]?\s*([가-힣A-Za-z ]{2,12}?)\s*[\)\]]?\s*[:：]?\s*(.*)$", raw)
    if not m:
        return None
    head = m.group(1).replace(" ", "")
    rest = m.group(2).strip()
    for canon, aliases in SECTION_ALIASES.items():
        for a in aliases:
            aa = a.replace(" ", "")
            if head == aa:
                return canon, rest
            if head.startswith(aa) and head[len(aa):] in PARTICLES:
                return canon, rest
    return None


def match_header(line: str) -> Optional[str]:
    r = match_header_line(line)
    return r[0] if r else None


def split_sections(text: str) -> Dict[str, str]:
    """평탄화된 문서 텍스트를 구획별로 나눈다 (첫 등장 구획 우선)."""
    if not text:
        return {}
    lines = [ln.strip() for ln in re.split(r"\n", norm_text(text))]
    out: Dict[str, List[str]] = {}
    cur: Optional[str] = None
    for ln in lines:
        hit = match_header_line(ln)
        if hit:
            cur, rest = hit
            out.setdefault(cur, [])
            if rest:
                out[cur].append(rest)
            continue
        if cur:
            out[cur].append(ln)
    return {k: norm_text("\n".join(v)) for k, v in out.items()}


COURSE_RE = re.compile(
    r"(교육생|교육과정|교육 과정|양성과정|양성 과정|아카데미|연수|실무교육|보수교육|법정교육|"
    r"전문가 과정|전문가과정|석사|최고위|강좌|특강|세미나|교육 모집|과정 모집|수강생|"
    r"입문과정|심화과정|기초과정|실무 과정|연수과정)")


def is_course_title(title: str) -> bool:
    t = title or ""
    if re.search(r"(석사|박사|대학원|학위과정|신입생)", t):
        return False    # 학위과정은 자격요건 연계 교육이 아님
    if re.search(r"(채용|합격자|발표|강사|선정결과|수료시험|입찰|공모전|공모)", t):
        return False    # 교육과정이 아니라 채용·결과·행사 공고
    return bool(COURSE_RE.search(t))


def clean_section(s: str, max_len: int = 900) -> str:
    if not s:
        return ""
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n+", "\n", s)
    s = re.sub(r"(\n\s*[※ㅇ○\-•]\s*)", r"\n\1", s)
    s = s.strip()
    return s if len(s) <= max_len else s[:max_len].rsplit("\n", 1)[0] + " …"


DOC_SPLIT_RE = re.compile(r"(?:^|\n)\s*(?:[①-⑩]|[0-9]{1,2}[\.\)]|[○ㅇ□▪◦\-•])\s*")


def split_documents(s: str) -> List[str]:
    """제출서류 구획을 서류 목록으로 쪼갠다."""
    if not s:
        return []
    s = re.sub(r"<br\s*/?>", "\n", s)
    s = strip_tags(s)
    parts = DOC_SPLIT_RE.split(s)
    if len(parts) <= 1:
        parts = re.split(r"\n|,|·", s)
    docs: List[str] = []
    for p in parts:
        p = p.strip(" .·-–—\t")
        p = re.sub(r"\s{2,}", " ", p)
        if not p or len(p) > 90:
            if p and len(p) > 90:
                docs.append(shorten(p, 90))
            continue
        if re.fullmatch(r"[0-9]+", p):
            continue
        docs.append(p)
    # 중복 제거
    seen, out = set(), []
    for d in docs:
        k = d.replace(" ", "")
        if k in seen:
            continue
        seen.add(k)
        out.append(d)
    return out[:14]


DEADLINE_HINTS = ["상시", "수시", "예산 소진", "예산소진", "예산 소진 시", "별도 안내",
                  "차수별", "모집 완료 시", "정원 마감", "선착순", "상시모집"]


def detect_deadline_text(*texts: str) -> str:
    for t in texts:
        if not t:
            continue
        for hint in DEADLINE_HINTS:
            if hint.replace(" ", "") in t.replace(" ", ""):
                m = re.search(r"[^\n]{0,40}" + re.escape(hint) + r"[^\n]{0,30}", t)
                return shorten(m.group(0) if m else hint, 80)
    return ""


def extract_fields_from_text(text: str) -> Dict[str, Any]:
    """첨부/본문 평탄화 텍스트에서 4대 정보 추출."""
    secs = split_sections(text)
    eligibility = clean_section(secs.get("자격", ""), 1200)
    documents = split_documents(secs.get("서류", ""))
    overview = clean_section(secs.get("개요", ""), 700)
    deadline_raw = clean_section(secs.get("마감", ""), 200)
    method = clean_section(secs.get("방법", ""), 400)
    contact = clean_section(secs.get("문의", ""), 200)

    # 자격요건을 못 찾았으면 자격 키워드 문장만 보수적으로 모은다
    if not eligibility:
        cand = []
        for ln in re.split(r"\n|(?<=[.다])\s", text):
            if re.search(r"(자격|대상|요건|제한)", ln) and 8 < len(ln) < 160:
                cand.append(ln.strip())
            if len(cand) >= 3:
                break
        eligibility = "\n".join(cand)

    if not documents:
        m = re.search(r"제출\s*서류[^\n]{0,10}?\n(.{10,500})", text, re.S)
        if m:
            documents = split_documents(m.group(1))

    return {
        "overview": overview,
        "eligibility": eligibility,
        "documents": documents,
        "deadlineText": deadline_raw,
        "applyMethod": method,
        "contact": contact,
        "prerequisiteEdu": bool(re.search(r"(이수|수료|양성과정|교육 필수|교육필수|자격 교육)", text)),
    }


# ----------------------------------------------------------------------------
# 첨부 텍스트 추출
# ----------------------------------------------------------------------------
def text_from_pdf(data: bytes, max_pages: int = 12) -> str:
    if fitz is None or not data:
        return ""
    try:
        doc = fitz.open(stream=data, filetype="pdf")
        chunks = []
        for i, page in enumerate(doc):
            if i >= max_pages:
                break
            chunks.append(page.get_text("text"))
        return norm_text("\n".join(chunks))
    except Exception:
        return ""


def text_from_hwpx(data: bytes, max_chars: int = 40000) -> str:
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        names = [n for n in z.namelist() if re.match(r"Contents/section\d+\.xml", n)]
        out = []
        for n in sorted(names):
            xml = z.read(n).decode("utf-8", "replace")
            xml = re.sub(r"(?i)</hp:p>|</hp:tr>|</hp:tc>", "\n", xml)
            xml = re.sub(r"(?i)<hp:tab[^>]*/>", "\t", xml)
            xml = re.sub(r"<[^>]+>", "", xml)
            out.append(html.unescape(xml))
        if not out:
            # Preview 텍스트 폴백
            if "Preview/PrvText.txt" in z.namelist():
                out.append(z.read("Preview/PrvText.txt").decode("utf-8", "replace"))
        return norm_text("\n".join(out))[:max_chars]
    except Exception:
        return ""


def text_from_attachment(name: str, data: bytes) -> str:
    n = (name or "").lower()
    if n.endswith(".pdf"):
        return text_from_pdf(data)
    if n.endswith(".hwpx"):
        return text_from_hwpx(data)
    if n.endswith(".txt"):
        try:
            return data.decode("utf-8", "replace")
        except Exception:
            return ""
    return ""  # .hwp(바이너리)·이미지 등은 이 환경에서 변환 불가 → 원문 확인


# ----------------------------------------------------------------------------
# 분류: AX 태그 · 공고 성격 · 겸업 조건
# ----------------------------------------------------------------------------
AX_RULES: List[Tuple[str, List[str]]] = [
    ("AX", ["ax", "에이엑스", "ai 전환", "ai전환", "인공지능 전환"]),
    ("AI", ["ai", "인공지능", "생성형", "챗gpt", "chatgpt", "llm", "초거대", "에이전트"]),
    ("디지털전환", ["디지털 전환", "디지털전환", "dx", "디지털화"]),
    ("스마트공장", ["스마트공장", "스마트 공장", "스마트제조", "스마트 제조", "스마트공방", "스마트상점"]),
    ("데이터", ["데이터", "빅데이터", "데이타", "data"]),
    ("클라우드", ["클라우드", "cloud", "saas"]),
    ("로봇·자동화", ["로봇", "자동화", "협동로봇", "rpa"]),
    ("IoT", ["iot", "사물인터넷", "센서"]),
    ("메타버스", ["메타버스", "가상융합", "xr"]),
    ("디지털교육", ["디지털 교육", "디지털교육", "ai 교육", "ai교육", "디지털 특성화"]),
]

# --- 성격 분류 신호 -----------------------------------------------------------------
# 전문가 개인(풀·평가·자문·멘토·강사)과 수행기관·법인(운영기관·공급기업·용역)을 나눈다.
# 제목 신호를 우선하고, 본문 신호는 '모집·선정' 문맥일 때만 보조로 쓴다.
EXPERT_TITLE_RE = re.compile(
    r"(전문가|평가위원|심의위원|자문위원|자문단|자문역|위원단|예비위원|심사위원|심사단|평가단|"
    r"멘토(?!링)|컨설턴트|컨설팅\s*위원|강사|전문위원|인력풀|인력\s*pool|pool|고문|"
    r"상담\s?위원|지도\s?위원|코디네이터|조사원|감리원|서포터즈|평가\s?위원단|선정\s?위원)")
# 제목에서 '모집·선정'의 대상이 전문가 개인임을 강하게 말하는 표현
STRONG_EXPERT_RE = re.compile(
    r"(평가\s?위원|심의\s?위원|자문\s?위원|자문단|위원단|예비위원|심사\s?위원|심사단|평가단|멘토단|"
    r"컨설턴트\s*(?:모집|등록|공모|pool)|전문가\s*(?:모집|등록|공모|pool|풀|상시자문)|인력풀|"
    r"인력\s*pool|전문위원|상담위원|지도위원|코디네이터|조사원|감리원|고문\s*변호사|"
    r"강사\s*(?:모집|단|pool)|위원\s*모집|위촉\s?위원|선정\s?위원|pool)")
# 전문가·위원 단어 바로 뒤에 '모집'이 와야 한다('참여기업 모집', '전문가 활용 지원'은 제외)
RECRUIT_EXPERT_RE = re.compile(
    r"(전문가|평가\s?위원|심의\s?위원|자문\s?위원|자문단|위원단|예비위원|심사\s?위원|심사단|평가단|"
    r"멘토(?!링)|컨설턴트|강사|전문위원|상담위원|조사원|고문|인력풀|pool)[^,。\n기업활용지원]{0,6}?"
    r"(모집|선정|공모|위촉|등록)")
# 수행기관·법인을 실제로 모집·선정하는 제목만
CORP_RECRUIT_RE = re.compile(
    r"((?:수행기관|운영기관|공급기업|위탁기관|컨설팅기관|전문기관|운영사(?!업)|감리기관|회계기관|지정기관|수탁기관|정산기관|대행기관)"
    r"[^,。\n]{0,18}?(?:모집|선정|공모|공고))"
    r"|((?:운영\s*)?파트너(?:스|기관)?\s*(?:추가\s*)?(?:모집|선정|공고))"
    r"|(입찰\s*(?:공고|재공고)|용역\s*(?:입찰|계약|공고)|사업자\s*선정|운영자\s*선정|위탁\s*운영)")
CORP_TITLE_RE = CORP_RECRUIT_RE
BENEFICIARY_RE = re.compile(
    r"(입주기업|참여\s*기업|수요기업|창업가|멘티|수혜기업|참여\s*소상공인|소상공인\s*모집|"
    r"중소기업\s*모집|참가기업|이용기업|신청기업|지원기업|참여\s*희망기업|희망기업|"
    r"지원대상|참여\s*연구기관|오픈이노베이션|활용\s*지원|활용사업|지원\s*모집|"
    r"예비창업자|창업자|창업팀|기업\s*상시\s*모집)")
NOISE_RE = re.compile(r"(채용|임기제|공무원|합격자|서류심사|면접심사|결과\s*안내|유의사항|선정결과|설명회|개최\s*결과|심의위원회|포상)")
KG_RE = re.compile(r"경영지도사")
# 경영지도사 외 전문자격만 요구하는 공고(고문변호사·회계사 등) → '내가 지원 검토'로 단정하지 않음
OTHER_PRO_RE = re.compile(r"(변호사|공인회계사|세무사|노무사|변리사|감정평가사|건축사|기술사|행정사|의사|약사)")
CORP_BODY_RE = re.compile(
    r"(수행기관\s*(?:모집|선정|공모)|운영기관\s*(?:모집|선정|공모)|공급기업\s*(?:모집|선정)|"
    r"위탁기관\s*(?:모집|선정)|입찰공고|용역\s*입찰|사업자\s*선정|컨소시엄)")
EXPERT_BODY_RE = re.compile(
    r"(평가\s?위원|심의\s?위원|자문\s?위원|자문단|위원단|예비위원|심사\s?위원|심사단|평가단|멘토단|"
    r"컨설턴트\s*(?:모집|등록|공모)|전문가\s*(?:모집|등록|공모|pool|풀)|인력풀|강사\s*(?:모집|pool)|전문위원)")

CORP_KEYS = ["개인사업자", "사업자등록", "사업자 등록", "법인사업자", "상근", "전담",
             "전일제", "용역계약", "용역 계약", "도급", "수행기관 등록", "기업진단기관",
             "컨설팅사", "컨설팅 회사", "업체 선정", "계약 체결"]
SUPPORT_KEYS = ["지원사업", "지원 사업", "바우처", "융자", "보조금", "수요기업", "참여기업 모집",
                "지원 공고", "지원공고", "컨설팅 지원", "컨설팅지원"]
EDU_KEYS = ["교육", "양성과정", "아카데미", "연수", "강좌", "과정 모집", "교육생", "아카데미",
            "실무교육", "특강", "세미나"]

NATURE_EXPERT = "전문가모집"
NATURE_CORP = "수행기관·법인참여"


def has_kw(text_low: str, kw: str) -> bool:
    """짧은 영문 약어(ai, ax, dx…)는 단어 경계로만 매칭해 'training' 같은 오탐을 막는다."""
    k = kw.lower()
    if re.fullmatch(r"[a-z0-9][a-z0-9\.\-]{0,4}", k):
        return re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", text_low) is not None
    return k in text_low


def _last_match(regex: re.Pattern, s: str) -> int:
    """제목에서 가장 뒤에 나오는 신호의 끝 위치. '운영기관 모집'(수행기관)처럼
    전문가 단어가 수식어로만 쓰인 경우를 가려내는 데 쓴다."""
    ms = list(regex.finditer(s))
    return ms[-1].end() if ms else -1


def classify(n: Dict[str, Any]) -> None:
    title = n.get("title") or ""
    summary = str(n.get("summary") or "")
    elig = str(n.get("eligibility") or "")
    category = str(n.get("category") or "")
    blob = " ".join([title, summary, elig, category])
    low = blob.lower()
    body = " ".join([summary, elig, category])

    # --- AX 태그
    tags: List[str] = []
    for tag, keys in AX_RULES:
        if any(has_kw(low, k) for k in keys):
            tags.append(tag)
    n["axTags"] = tags

    # --- 성격
    beneficiary = bool(BENEFICIARY_RE.search(title))
    body_expert = bool(EXPERT_BODY_RE.search(body))
    body_corp = bool(CORP_BODY_RE.search(body))
    kg_qual = bool(KG_RE.search(title) or KG_RE.search(elig))
    exp_pos = max(_last_match(STRONG_EXPERT_RE, title), _last_match(EXPERT_TITLE_RE, title))
    corp_sig_pos = _last_match(CORP_TITLE_RE, title)
    title_expert = exp_pos >= 0
    title_corp = corp_sig_pos >= 0

    expert = False
    corp = False
    noise = bool(NOISE_RE.search(title)) and not kg_qual
    recruit_word = bool(re.search(r"(모집|선정|공모|위촉|등록|pool)", title))
    rec_exp = bool(RECRUIT_EXPERT_RE.search(title)) or bool(
        STRONG_EXPERT_RE.search(title) and recruit_word)
    tight_exp = bool(RECRUIT_EXPERT_RE.search(title))
    rec_corp = bool(CORP_RECRUIT_RE.search(title))
    bid_like = bool(re.search(r"(용역|입찰\s*공고)", title))
    if noise:
        pass
    elif bid_like and not tight_exp:
        corp = True
    elif beneficiary:
        # 수혜기업·소상공인 모집 — '전문가·위원 모집'이 모집 대상일 때만 예외
        expert = tight_exp or (kg_qual and corp_sig_pos < 0)
    elif rec_exp and (not rec_corp or exp_pos >= corp_sig_pos):
        expert = True
    elif rec_corp:
        corp = True
        expert = kg_qual
    elif kg_qual:
        expert = True
    # 지도사회 컨설팅 공지의 [모집]·[위촉] 관행
    if not expert and not corp and not noise and n.get("source") == "kmtca" and not beneficiary \
            and re.match(r"\s*\[?\s*(모집|위촉|공모)\s*\]?", title):
        expert = True

    nature: List[str] = []
    if expert:
        nature.append(NATURE_EXPERT)
    if corp:
        nature.append(NATURE_CORP)
    if re.search(r"(교육|양성|아카데미|연수)", title) and any(k in blob for k in EDU_KEYS):
        nature.append("교육")
    if not nature:
        if any(k in blob for k in SUPPORT_KEYS) or beneficiary:
            nature.append("기업지원")
        elif "교육" in blob:
            nature.append("교육")
        else:
            nature.append("기타")
    order = {NATURE_EXPERT: 0, NATURE_CORP: 1, "기업지원": 2, "교육": 3, "기타": 4}
    nature = sorted(dict.fromkeys(nature), key=lambda x: order.get(x, 9))
    n["nature"] = nature
    n["primaryNature"] = nature[0]

    # --- 겸업/재직 조건
    emp: List[str] = []
    part_time = bool(expert or EXPERT_BODY_RE.search(blob) or any(
        k in blob for k in ["비상근", "위촉", "평가위원", "자문위원", "멘토", "강사"]))
    full_time = any(k in blob for k in ["상근", "전담", "전일제", "풀타임"])
    corp_signal = any(k in blob for k in CORP_KEYS) or corp
    if part_time and not full_time:
        emp.append("재직자 가능·평가/자문위원")
    if corp:
        emp.append("사업자·법인 참여")
    if corp_signal and full_time and not part_time:
        emp.append("사업자·겸업주의")
    if "기업지원" in nature:
        emp.append("기업지원(컨설팅 연계)")
    n["employment"] = emp
    n["employmentRisk"] = (("사업자·겸업주의" in emp) or (corp and full_time)) and not any(
        e.startswith("재직자") for e in emp)
    n["expertQualified"] = kg_qual

    # --- 사용자 관점 한 줄
    if NATURE_EXPERT in nature and not n["employmentRisk"]:
        n["fit"] = "내가 지원 검토"
    elif NATURE_CORP in nature and not n["employmentRisk"]:
        n["fit"] = "법인·기관 참여 검토"
    elif n["employmentRisk"]:
        n["fit"] = "겸업 리스크"
    elif "기업지원" in nature:
        n["fit"] = "고객사 지원"
    elif "교육" in nature:
        n["fit"] = "내 교육"
    else:
        n["fit"] = "참고"
    # 다른 전문자격만 요구하는 개인 모집(변호사·회계사 등)은 '내가 지원'으로 단정하지 않는다
    if n["fit"] == "내가 지원 검토" and OTHER_PRO_RE.search(title + " " + elig) \
            and not kg_qual:
        n["fit"] = "자격요건 확인"


# ----------------------------------------------------------------------------
# 교육 매칭 규칙 (실제 수집된 교육 데이터에만 연결)
# ----------------------------------------------------------------------------
# (공고에서 찾을 키워드, 교육제목에서 찾을 키워드, 추천 이유, 이 성격의 공고에만 적용)
EDU_RULES: List[Tuple[List[str], List[str], str, Optional[str]]] = [
    (["희망리턴패키지"], ["희망리턴패키지"], "희망리턴패키지 컨설턴트·취업교육 이수 요건 확인", None),
    (["스마트공장", "스마트제조", "스마트공방", "스마트상점"], ["스마트", "제조"], "스마트공장·제조혁신 수행 인력 교육", None),
    (["esg", "지속가능"], ["esg", "지속가능"], "ESG 컨설팅 역량 교육", None),
    (["재기", "폐업", "재창업"], ["재기", "폐업", "재창업"], "재기지원·폐업 컨설팅 교육", None),
    (["ax", "인공지능", "ai", "디지털 전환", "디지털전환", "데이터"], ["ai", "인공지능", "디지털", "데이터", "ax"], "AX·디지털 전환 교육", None),
    (["경영지도사", "지도사"], ["법정교육", "보수교육", "지도사"], "지도사 법정·보수교육", None),
    (["컨설턴트", "컨설팅 수행", "컨설팅사", "수행기관"], ["컨설팅", "컨설턴트"], "컨설팅 전문가 양성과정", "전문가모집"),
    (["수출", "해외", "글로벌"], ["수출", "해외", "글로벌"], "수출·해외진출 지원 교육", None),
    (["상권", "전통시장", "골목"], ["상권", "전통시장", "골목"], "상권·전통시장 전문인력 양성", None),
    (["기업진단"], ["기업진단"], "기업진단 실무교육", None),
    (["노무", "인사", "인적자원"], ["노무", "인사", "인적자원"], "인사·노무 실무 교육", None),
    (["판로", "온라인", "이커머스", "플랫폼"], ["판로", "온라인", "이커머스"], "온라인 판로·플랫폼 교육", None),
]


def match_educations(n: Dict[str, Any], educations: List[Dict[str, Any]],
                     limit: int = 2) -> None:
    """공고 자격요건에 필요한 교육·양성과정을 '실제 수집된 과정' 중에서만 연결한다."""
    blob = " ".join(str(n.get(k) or "") for k in
                    ("title", "summary", "eligibility", "prerequisiteText")).lower()
    if not blob.strip():
        return
    scored: Dict[str, Tuple[int, Dict[str, Any], str]] = {}
    nature = n.get("nature") or []
    for keys, match_keys, reason, only_nature in EDU_RULES:
        if only_nature and only_nature not in nature:
            continue
        if not any(has_kw(blob, k) for k in keys):
            continue
        for e in educations:
            if not e.get("isCourse"):
                continue
            title = e["title"]
            if re.search(r"(석사|박사|대학원|학위과정|신입생)", title):
                continue
            if e.get("closed") or re.search(r"^\s*\[(마감|접수마감|종료)\]", title):
                continue    # 이미 마감된 과정은 추천하지 않음
            tlow = title.lower()
            score = 0
            if any(has_kw(tlow, m) for m in match_keys):
                score += 3
            if e.get("source") == "한국경영기술지도사회":
                score += 2
            if n.get("axTags") and set(n["axTags"]) & set(e.get("tags") or []):
                score += 2
            if any(w in tlow for w in ("지원사업", "신청기업", "참여기업", "수요기업")):
                score -= 3
            if "전문가모집" in (n.get("nature") or []) and e.get("board") in ("교육공지", "법정교육공지"):
                score += 1
            if score < 3:
                continue
            prev = scored.get(e["id"])
            if prev is None or score > prev[0]:
                scored[e["id"]] = (score, e, reason)
    best = sorted(scored.values(), key=lambda x: (-x[0], x[1].get("periodEnd") or ""))[:limit]
    n["educationIds"] = [b[1]["id"] for b in best]
    n["educationReasons"] = [b[2] for b in best]
    n["prerequisiteEdu"] = bool(n.get("prerequisiteEdu")) or bool(
        best and any(w in blob for w in ["이수", "수료", "필수", "양성과정"]))


# ----------------------------------------------------------------------------
# 1) 한국경영기술지도사회
# ----------------------------------------------------------------------------
KMTCA_BOARDS = [
    # (page id, 라벨, 수집 페이지 수, 성격)
    ("23", "컨설팅 공지", 5, "notice"),
    ("28", "교육공지", 3, "education"),
    ("198", "법정교육공지", 3, "education"),
    ("128", "협회공지", 1, "notice"),
]


def kmtca_list(board: str, pages: int = 1) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for pg in range(1, pages + 1):
        url = f"https://www.kmtca.or.kr/?p={board}&tab=" + (f"&page={pg}" if pg > 1 else "")
        html_text = http_get(url, cache_key=f"kmtca_list_{board}_{pg}")
        if not html_text:
            continue
        body = html_text
        rows = re.findall(
            r'<td>(\d+)</td>\s*<td class="txt_left"><a href="([^"]+mode=view[^"]+)"[^>]*>(.*?)</a>',
            body, re.S)
        for num, href, title in rows:
            href = html.unescape(href)
            idx = re.search(r"idx=(\d+)", href)
            items.append({
                "board": board,
                "num": num,
                "idx": idx.group(1) if idx else num,
                "url": urljoin("https://www.kmtca.or.kr/", href),
                "title": strip_tags(html.unescape(title)).strip(),
            })
        time.sleep(0.3)
    # 중복 제거
    seen, out = set(), []
    for it in items:
        if it["idx"] in seen:
            continue
        seen.add(it["idx"])
        out.append(it)
    return out


def kmtca_detail(board: str, item: Dict[str, Any]) -> Dict[str, Any]:
    url = item["url"]
    html_text = http_get(url, cache_key=f"kmtca_view_{board}_{item['idx']}")
    if not html_text:
        return item
    m = re.search(r'<td colspan="3" class="subject">(.*?)</td>', html_text, re.S)
    if m:
        item["title"] = strip_tags(m.group(1)).strip()
    m = re.search(r"작성일\s*:\s*\n?\s*(\d{4}-\d{2}-\d{2})", html_text)
    if m:
        item["date"] = m.group(1)
    m = re.search(r'담당부서</span>([^<]+)</li>\s*<li><span>전화번호</span>([^<]+)</li>', html_text, re.S)
    if m:
        item["dept"] = strip_tags(m.group(1)).strip()
        item["phone"] = strip_tags(m.group(2)).strip()

    # 첨부파일
    attaches = []
    for fm in re.finditer(r'<a href="(/inc/down\.php\?fileidx=\d+)">([^<]+)</a>', html_text):
        attaches.append({"name": strip_tags(fm.group(2)).strip(),
                         "url": urljoin("https://www.kmtca.or.kr/", fm.group(1))})
    item["attachments"] = attaches

    # 본문 텍스트 (이미지뿐인 공지도 있음)
    cm = re.search(r'<div id="bbsContent"[^>]*>(.*?)</div>\s*<!-- //view -->', html_text, re.S)
    body_text = strip_tags(cm.group(1)) if cm else ""
    body_text = re.sub(r"\s+", " ", body_text).strip()
    item["bodyText"] = body_text if len(body_text) > 40 else ""

    # 첨부 문서에서 본문 확보 (PDF > HWPX) — 표·공고문인 PDF/HWPX 를 앞에 둔다
    attach_text = ""
    readable = [a for a in attaches if a["name"].lower().endswith((".pdf", ".hwpx"))]
    readable.sort(key=lambda a: 0 if a["name"].lower().endswith(".pdf") else 1)
    for a in readable[:3]:
        low = a["name"].lower()
        data = http_get(a["url"], cache_key="kmtca_file_" + re.sub(r"\D", "", a["url"]),
                        ext=os.path.splitext(low)[1].lstrip("."), binary=True)
        if data:
            t = text_from_attachment(a["name"], data)
            if len(t) > len(attach_text):
                attach_text = t
        time.sleep(0.2)
    item["attachText"] = attach_text

    # 원문 링크가 본문에 있으면 추출 (원기관 공고)
    links = re.findall(r'href="(https?://[^"]+)"', html_text)
    ext = [l for l in links if "kmtca.or.kr" not in l
           and not re.search(r"\.(css|js|png|gif|jpg|ico)", l)]
    item["externalLinks"] = list(dict.fromkeys(ext))[:3]
    return item


def collect_kmtca(notices: List[Dict[str, Any]], educations: List[Dict[str, Any]],
                  fast: bool, page_cap: int = 5) -> Dict[str, int]:
    counts = {"kmtca_consulting": 0, "kmtca_education": 0, "kmtca_assoc": 0}
    for board, label, pages, kind in KMTCA_BOARDS:
        log(f"  · 지도사회 {label} (p={board}) …")
        items = kmtca_list(board, pages=1 if fast else min(pages, page_cap))
        for it in items:
            if not fast and not over_budget():
                it = kmtca_detail(board, it)
            text_all = "\n".join(x for x in [it.get("bodyText"), it.get("attachText")] if x)
            fields = extract_fields_from_text(text_all) if text_all else {}
            title = it["title"]
            is_edu = kind == "education" or re.search(r"(교육|양성|아카데미|연수|과정)", title)
            rec = {
                "id": f"kmtca:{board}:{it['idx']}",
                "source": "kmtca",
                "sourceLabel": "한국경영기술지도사회",
                "board": label,
                "org": "한국경영기술지도사회" + (f" {it.get('dept')}" if it.get("dept") else ""),
                "title": title,
                "url": it["url"],
                "postedAt": it.get("date"),
                "applyStart": None,
                "applyEnd": None,
                "deadlineText": fields.get("deadlineText") or "",
                "summary": (it.get("bodyText") or "")[:400] or (fields.get("overview") or ""),
                "eligibility": fields.get("eligibility") or "",
                "documents": fields.get("documents") or [],
                "applyMethod": fields.get("applyMethod") or "",
                "contact": (fields.get("contact") or " ".join(
                    x for x in [it.get("dept"), it.get("phone")] if x)),
                "attachments": it.get("attachments") or [],
                "sourceUrl": (it.get("externalLinks") or [None])[0],
                "hasDetail": bool(text_all),
                "detailNote": "" if text_all else "본문이 이미지로만 게시됨 · 첨부 원문 확인",
                "prerequisiteText": fields.get("eligibility") or "",
                "prerequisiteEdu": bool(fields.get("prerequisiteEdu")),
            }
            # 마감일: 본문/첨부 → 제목(~11.3 마감) 순으로 보강
            resolve_deadline(rec, text_all)

            classify(rec)
            exists = {n["id"] for n in notices}
            if rec["id"] not in exists:
                notices.append(rec)
            if is_edu:
                educations.append({
                    "id": "edu:" + rec["id"],
                    "noticeId": rec["id"],
                    "title": title,
                    "org": rec["org"],
                    "url": rec["url"],
                    "source": rec["sourceLabel"],
                    "board": label,
                    "date": rec.get("postedAt"),
                    "periodEnd": rec.get("applyEnd"),
                    "summary": shorten(rec.get("summary") or "", 180),
                    "tags": [label] + rec.get("axTags", []),
                    "isCourse": is_course_title(title),
                })
                counts["kmtca_education" if board in ("28", "198") else "kmtca_assoc"] += 1
            else:
                counts["kmtca_consulting"] += 1
    return counts


# ----------------------------------------------------------------------------
# 2) K-Startup
# ----------------------------------------------------------------------------
def collect_kstartup(notices: List[Dict[str, Any]], educations: List[Dict[str, Any]],
                     fast: bool, detail_limit: int = 400) -> int:
    log("  · K-Startup RSS …")
    xml = http_get("https://www.k-startup.go.kr/web/contents/rss/bizpbanc-ongoing.do",
                   cache_key="kstartup_rss", ext="xml")
    if not xml:
        return 0
    items = re.findall(r"<item>(.*?)</item>", xml, re.S)
    count = 0
    logs = 0
    for raw in items:
        def grab(tag: str) -> str:
            m = re.search(rf"<{tag}>(.*?)</{tag}>", raw, re.S)
            return strip_tags(html.unescape(m.group(1))) if m else ""
        title = grab("title")
        link = grab("link")
        pub = grab("pubDate")
        if not title or not link:
            continue
        m = re.search(r"id=(\d+)", link)
        pid = m.group(1) if m else link[-12:]
        rec: Dict[str, Any] = {
            "id": f"kstartup:{pid}",
            "source": "kstartup",
            "sourceLabel": "K-Startup",
            "org": "",
            "title": title,
            "url": link.replace("http://", "https://"),
            "postedAt": None,
            "applyStart": None,
            "applyEnd": None,
            "summary": "",
            "eligibility": "",
            "documents": [],
            "applyMethod": "",
            "contact": "",
            "attachments": [],
            "hasDetail": False,
        }
        if pub:
            try:
                rec["postedAt"] = datetime.strptime(pub[:16].strip(),
                                                    "%a, %d %b %Y").date().isoformat()
            except Exception:
                pass

        if not fast and logs < detail_limit and not over_budget():
            logs += 1
            d = http_get(rec["url"], cache_key=f"ks_{pid}")
            if d:
                rec.update(parse_kstartup_detail(d))
                if rec.get("periodRaw") and not rec.get("deadlineText"):
                    rec["deadlineText"] = rec["periodRaw"]
            time.sleep(0.25)
            if logs % 40 == 0:
                log(f"      … K-Startup 상세 {logs}건")

        resolve_deadline(rec, "")
        classify(rec)
        if re.search(r"(교육|양성|아카데미|연수)", rec["title"]) and "교육" in rec["title"]:
            educations.append({
                "id": "edu:" + rec["id"], "noticeId": rec["id"], "title": rec["title"],
                "org": rec["org"] or "K-Startup", "url": rec["url"],
                "source": "K-Startup", "board": "공고", "date": rec.get("postedAt"),
                "periodEnd": rec.get("applyEnd"),
                "summary": shorten(rec.get("summary") or "", 180),
                "tags": ["K-Startup"] + rec.get("axTags", []),
                "isCourse": is_course_title(rec["title"]),
            })
        notices.append(rec)
        count += 1
    return count


def parse_kstartup_detail(html_text: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {"hasDetail": True}
    m = re.search(r'<div class="title" id="scrTitle">\s*<h3>(.*?)</h3>', html_text, re.S)
    if m:
        out["title"] = strip_tags(m.group(1))

    # 지원분야 / 모집유형 등 상단 필드
    def field(name: str) -> str:
        mm = re.search(r'<p class="tit">\s*' + re.escape(name) + r'\s*</p>\s*<p class="txt">(.*?)</p>',
                       html_text, re.S)
        return strip_tags(mm.group(1)) if mm else ""

    out["category"] = field("지원분야") or field("분야")
    out["targetField"] = field("신청대상")
    out["region"] = field("지역") or field("소재지")

    m = re.search(r'<p class="num_txt">(.*?)</p>\s*<p class="tit_bl">(.*?)</p>', html_text, re.S)
    if m:
        out["noticeNo"] = strip_tags(m.group(1))
        if not out.get("title"):
            out["title"] = strip_tags(m.group(2))

    m = re.search(r'<p class="date">\s*([^<]+)<br\s*/?>\s*([^<]*)</div>', html_text, re.S)
    if m:
        out["postedAt"] = smart_date(m.group(1)) or out.get("postedAt")
        out["org"] = strip_tags(m.group(2)).strip()

    m = re.search(r'<div class="box_inner">.*?<p class="txt">(.*?)</p>', html_text, re.S)
    if m:
        out["summary"] = strip_tags(m.group(1))[:600]

    m = re.search(r'id="aplyPeriod">(.*?)</p>', html_text, re.S)
    if m:
        period = re.sub(r"\s+", " ", strip_tags(m.group(1)))
        out["periodRaw"] = period
        dates = re.findall(r"20\d{2}[.\-/]\s*\d{1,2}[.\-/]\s*\d{1,2}", period)
        if dates:
            out["applyStart"] = smart_date(dates[0])
            if len(dates) > 1:
                out["applyEnd"] = smart_date(dates[-1])

    # information_list 구획 — 제목(title) + 항목(tit→txt) 쌍으로 파싱
    secs: Dict[str, str] = {}
    pairs: Dict[str, str] = {}
    for block in re.findall(r'<div class="information_list">(.*?)(?=<div class="information_list"|<div class="guide_wrap")',
                            html_text, re.S):
        tm = re.search(r'<p class="title">(.*?)</p>', block, re.S)
        if tm:
            key = strip_tags(tm.group(1)).strip()
            vals = re.findall(r'<p class="(?:txt|list)">(.*?)</p>', block, re.S)
            txt = "\n".join(strip_tags(v) for v in vals if strip_tags(v).strip())
            if txt.strip():
                secs[key] = txt.strip()
        for pm in re.finditer(r'<p class="tit">\s*(.*?)\s*</p>\s*(?:<div[^>]*>\s*)?'
                              r'(?:<p class="(?:txt|list)">(.*?)</p>|<p class="txt"[^>]*>(.*?)</div>)',
                              block, re.S):
            tit = strip_tags(pm.group(1)).strip()
            val = strip_tags(pm.group(2) or pm.group(3) or "").strip()
            if tit and val:
                pairs[tit] = val

    def pick(*names: str) -> str:
        for n in names:
            for k, v in pairs.items():
                if n in k:
                    return v
        for n in names:
            for k, v in secs.items():
                if n in k:
                    return v
        return ""

    elig_parts = []
    for key in ("신청대상", "지원대상", "자격요건", "참가자격", "모집대상"):
        v = pick(key)
        if v:
            elig_parts.append(f"{key}: {v}")
    exc = pick("제외대상")
    if exc:
        elig_parts.append(f"제외대상: {exc}")
    out["eligibility"] = "\n".join(dict.fromkeys(elig_parts))
    docs_raw = pick("제출서류")
    out["documents"] = split_documents(docs_raw) if docs_raw else []
    out["applyMethod"] = pick("신청방법", "접수방법")
    out["contact"] = pick("문의처")
    out["supportContent"] = pick("지원내용")
    out["selection"] = pick("선정절차", "평가방법")
    if not out.get("summary"):
        out["summary"] = (out.get("supportContent") or "")[:600]
    m = re.search(r'<div class="box_inner">(.*?)</div>\s*</div>\s*<div class="information_list-wrap">', html_text, re.S)
    if m:
        body = strip_tags(m.group(1))
        out["detailBody"] = body[:2000]
    return out


# ----------------------------------------------------------------------------
# 3) 소상공인24 (비로그인 JSON API)
# ----------------------------------------------------------------------------
SBIZ_HEADERS = {
    "User-Agent": UA,
    "Content-Type": "application/json",
    "Origin-Method": "GET",
    "Origin": "https://www.sbiz24.kr",
    "Referer": "https://www.sbiz24.kr/",
    "Accept": "application/json, text/plain, */*",
}


def sbiz_post(path: str, payload: Dict[str, Any], cache_key: Optional[str] = None):
    if cache_key:
        p = cache_path(cache_key, "json")
        if os.path.exists(p) and not REFRESH:
            try:
                return json.load(open(p, encoding="utf-8"))
            except Exception:
                pass
    try:
        r = requests.post("https://www.sbiz24.kr" + path, headers=SBIZ_HEADERS,
                          json=payload, timeout=30)
        if r.status_code != 200:
            log(f"    ! sbiz24 {path} {r.status_code}")
            return None
        data = r.json()
        if cache_key:
            with open(cache_path(cache_key, "json"), "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
        return data
    except Exception as e:
        log(f"    ! sbiz24 {path} 실패 {e}")
        return None


def collect_sbiz24(notices: List[Dict[str, Any]], educations: List[Dict[str, Any]],
                   fast: bool, detail_limit: int = 120) -> int:
    log("  · 소상공인24 API …")
    # 페이지 파라미터는 startRow/endRow (한 번에 전체 수신 가능)
    first = sbiz_post("/api/pbanc/sbiz24PbancList",
                      {"search": {}, "sortModel": [], "startRow": 0, "endRow": 1000},
                      cache_key="sbiz_list_all")
    if not first:
        return 0
    d = first["data"]["default"]
    total = int(d["page"].get("totalElements") or 0)
    rows = list(d["list"])
    # 중복 제거 (혹시 모를 중복 응답 대비)
    seen_sn, uniq = set(), []
    for it in rows:
        if it.get("pbancSn") in seen_sn:
            continue
        seen_sn.add(it.get("pbancSn"))
        uniq.append(it)
    rows = uniq
    log(f"      소진공 목록 {len(rows)}건 / total {total}")

    # 통합공고(지자체) 목록 — 지자체 지원사업 보강
    comb = sbiz_post("/api/combinePbanc/list",
                     {"search": {}, "sortModel": [], "startRow": 0, "endRow": 2000},
                     cache_key="sbiz_combine_all")
    comb_rows = []
    if comb:
        cd = comb["data"]["default"]
        for it in cd.get("list", []):
            if it.get("pbancGubun") == "D":          # D = 지자체
                comb_rows.append(it)
        log(f"      지자체 통합공고 {len(comb_rows)}건")

    # 상세 수집 대상: AX·전문가·교육 관련 우선
    def prio(it: Dict[str, Any]) -> int:
        t = (it.get("pbancNm") or "")
        s = 0
        if re.search(r"(AI|인공지능|디지털|데이터|스마트|AX)", t, re.I):
            s += 3
        if re.search(r"(교육|양성|아카데미|연수|전문가|컨설턴트|위탁|수행기관|평가위원|희망리턴)", t):
            s += 3
        if it.get("aplyPsbltySe") == "Y":
            s += 1
        return s

    detail_targets = sorted(rows, key=prio, reverse=True)[: (0 if fast else detail_limit)]
    detail_map: Dict[int, Dict[str, Any]] = {}
    for i, it in enumerate(detail_targets, 1):
        if over_budget():
            log("      … 시간 예산 도달 — 남은 상세는 다음 실행에서")
            break
        sn = it["pbancSn"]
        res = sbiz_post(f"/api/pbanc/{sn}", {"search": {}, "sortModel": []},
                        cache_key=f"sbiz_detail_{sn}")
        if res:
            det = res.get("data", {}).get("default") or {}
            detail_map[sn] = det
        if i % 30 == 0:
            log(f"      … 소상공인24 상세 {i}/{len(detail_targets)}")
        time.sleep(0.12)

    n_added = 0
    for it in rows:
        sn = it["pbancSn"]
        det = detail_map.get(sn, {})
        body_html = det.get("pbancDtlCn") or ""
        body_text = strip_tags(body_html)
        fields = extract_fields_from_text(body_text) if body_text else {}
        start = (it.get("rcptPd") or {}).get("from")
        end = (it.get("rcptPd") or {}).get("to")
        rec = {
            "id": f"sbiz24:{sn}",
            "source": "sbiz24",
            "sourceLabel": "소상공인24",
            "org": it.get("departNm") or det.get("departNm") or "소상공인시장진흥공단",
            "title": html.unescape(it.get("pbancNm") or ""),
            "url": f"https://www.sbiz24.kr/#/pbanc/{sn}",
            "postedAt": (it.get("bizPd") or {}).get("from"),
            "applyStart": start[:10] if start else None,
            "applyEnd": end[:10] if end else None,
            "deadlineText": fields.get("deadlineText") or "",
            "summary": (det.get("sprtBizNm") or fields.get("overview") or "")[:400],
            "eligibility": fields.get("eligibility") or "",
            "documents": fields.get("documents") or [],
            "applyMethod": fields.get("applyMethod") or "",
            "contact": fields.get("contact") or "",
            "attachments": [],
            "applyUrl": det.get("bizAplySiteUrlAddr") or "",
            "category": it.get("rcrtTypeCdNm") or det.get("rcrtTypeCdNm") or "",
            "region": it.get("regionNm") or det.get("regionNm") or "",
            "hasDetail": bool(body_text),
            "ddlnDayCnt": it.get("ddlnDayCnt"),
            "status": "신청가능" if it.get("aplyPsbltySe") == "Y" else "마감",
            "prerequisiteEdu": bool(fields.get("prerequisiteEdu")),
        }
        if body_text:
            rec["summary"] = rec["summary"] or shorten(body_text, 300)
        for af in (det.get("attachFiles") or [])[:5]:
            if isinstance(af, dict):
                rec["attachments"].append({
                    "name": af.get("fileNm") or af.get("orgnlFileNm") or "",
                    "url": af.get("fileUrl") or "",
                })
        resolve_deadline(rec, body_text)
        classify(rec)
        notices.append(rec)
        n_added += 1
        if re.search(r"(교육|양성|아카데미|연수)", rec["title"]):
            educations.append({
                "id": "edu:" + rec["id"], "noticeId": rec["id"], "title": rec["title"],
                "org": rec["org"], "url": rec["url"], "source": "소상공인24",
                "board": "교육·훈련", "date": rec.get("postedAt"),
                "periodEnd": rec.get("applyEnd"),
                "summary": shorten(rec.get("summary") or "", 180),
                "tags": ["소상공인24"] + rec.get("axTags", []),
                "isCourse": is_course_title(rec["title"]),
            })

    # 지자체 통합공고 (목록 정보)
    seen_titles = {n["title"].replace(" ", "") for n in notices}
    for it in comb_rows:
        title = html.unescape(it.get("pbancNm") or "").strip()
        if not title or title.replace(" ", "") in seen_titles:
            continue
        seen_titles.add(title.replace(" ", ""))
        start = (it.get("rcptPd") or {}).get("from")
        end = (it.get("rcptPd") or {}).get("to")
        rec = {
            "id": f"sbiz24c:{it.get('pbancSn')}",
            "source": "sbiz24",
            "sourceLabel": "소상공인24(지자체)",
            "org": it.get("hstgNm") or it.get("departNm") or "지자체",
            "title": title,
            "url": "https://www.sbiz24.kr/#/combinePbancList",
            "applyStart": start[:10] if start else None,
            "applyEnd": end[:10] if end else None,
            "region": it.get("regionNm") or "",
            "category": it.get("rcrtTypeCdNm") or "",
            "hasDetail": False,
            "detailNote": "지자체 통합공고 목록 정보 · 상세는 소상공인24에서 확인",
            "summary": "",
        }
        classify(rec)
        notices.append(rec)
        n_added += 1
    return n_added


# ----------------------------------------------------------------------------
# 4) 기업마당 (엑셀 목록 + 상세 + 첨부)
# ----------------------------------------------------------------------------
def collect_bizinfo(notices: List[Dict[str, Any]], educations: List[Dict[str, Any]],
                    fast: bool, detail_limit: int = 80) -> int:
    log("  · 기업마당 엑셀 목록 …")
    data = http_get("https://www.bizinfo.go.kr/sii/siia/selectSIIA200ExcelDownload.do",
                    cache_key="bizinfo_list", ext="xlsx", binary=True)
    if not data:
        return 0
    if openpyxl is None:
        log("    ! openpyxl 없음 — 기업마당 건너뜀")
        return 0
    tmp = os.path.join(CACHE_DIR, "bizinfo_list_tmp.xlsx")
    with open(tmp, "wb") as f:
        f.write(data)
    wb = openpyxl.load_workbook(tmp, data_only=True)   # read_only 는 dimension 오류가 있어 일반 모드
    ws = wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))[1:]
    log(f"      엑셀 {len(rows)}행")

    keep: List[Dict[str, Any]] = []
    for r in rows:
        if not r or not r[4]:
            continue
        end_iso = smart_date(r[6]) if r[6] else None
        # 마감 지난 공고는 제외 (최근 7일 이내 마감 포함)
        if end_iso:
            try:
                if date.fromisoformat(end_iso) < TODAY - timedelta(days=7):
                    continue
            except ValueError:
                pass
        keep.append({
            "no": r[0], "dept": r[1], "org": r[2], "field": r[3], "title": str(r[4]).strip(),
            "start": smart_date(r[5]) if r[5] else None, "end": end_iso,
            "posted": smart_date(r[7]) if r[7] else None, "url": r[8],
        })
    log(f"      마감 유효 {len(keep)}건")

    def prio(it: Dict[str, Any]) -> int:
        t = it["title"]
        s = 0
        if re.search(r"(AI|인공지능|AX|디지털|데이터|스마트|클라우드|자동화|로봇)", t, re.I):
            s += 4
        if re.search(r"(컨설팅|컨설턴트|전문가|평가위원|멘토|수행기관|지도사)", t):
            s += 4
        if it["field"] == "경영":
            s += 2
        if re.search(r"(경기|성남|분당)", t):
            s += 2
        if re.search(r"(교육|양성|아카데미)", t):
            s += 2
        d = dday(it["end"])
        if d is not None and 0 <= d <= 7:
            s += 3
        return s

    targets = sorted(keep, key=prio, reverse=True)[: (0 if fast else detail_limit)]
    detail: Dict[str, Dict[str, Any]] = {}
    for i, it in enumerate(targets, 1):
        if over_budget():
            log("      … 시간 예산 도달 — 남은 상세는 다음 실행에서")
            break
        pid = re.search(r"pblancId=([A-Za-z0-9_]+)", it["url"] or "")
        key = pid.group(1) if pid else str(it["no"])
        html_text = http_get(it["url"], cache_key=f"biz_{key}")
        if not html_text:
            continue
        detail[key] = parse_bizinfo_detail(html_text, key)
        if i % 25 == 0:
            log(f"      … 기업마당 상세 {i}/{len(targets)}")
        time.sleep(0.25)

    n = 0
    for it in keep:
        pid = re.search(r"pblancId=([A-Za-z0-9_]+)", it["url"] or "")
        key = pid.group(1) if pid else str(it["no"])
        det = detail.get(key, {})
        rec = {
            "id": f"bizinfo:{key}",
            "source": "bizinfo",
            "sourceLabel": "기업마당",
            "org": (it["org"] or "") + (f" · {it['dept']}" if it["dept"] else ""),
            "title": it["title"],
            "url": it["url"],
            "postedAt": it["posted"],
            "applyStart": it["start"],
            "applyEnd": it["end"],
            "deadlineText": det.get("deadlineText") or "",
            "category": it["field"] or "",
            "summary": det.get("overview") or "",
            "eligibility": det.get("eligibility") or "",
            "documents": det.get("documents") or [],
            "applyMethod": det.get("applyMethod") or "",
            "contact": det.get("contact") or "",
            "attachments": det.get("attachments") or [],
            "sourceUrl": det.get("sourceUrl") or "",
            "hasDetail": bool(det),
            "detailNote": "" if det else "목록 정보만 수집 · 본문은 원문 확인",
            "prerequisiteText": det.get("allText", "")[:4000],
            "prerequisiteEdu": bool(det.get("prerequisiteEdu")),
        }
        resolve_deadline(rec, "")
        classify(rec)
        notices.append(rec)
        n += 1
        if re.search(r"(교육|양성|아카데미|연수)", rec["title"]):
            educations.append({
                "id": "edu:" + rec["id"], "noticeId": rec["id"], "title": rec["title"],
                "org": rec["org"], "url": rec["url"], "source": "기업마당",
                "board": "교육·훈련", "date": rec.get("postedAt"),
                "periodEnd": rec.get("applyEnd"),
                "summary": shorten(rec.get("summary") or "", 180),
                "tags": ["기업마당"] + rec.get("axTags", []),
                "isCourse": is_course_title(rec["title"]),
            })
    return n


def parse_bizinfo_detail(html_text: str, key: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    secs: Dict[str, str] = {}
    for m in re.finditer(r'<span class="s_title">(.*?)</span>\s*<div class="txt"[^>]*>(.*?)</div>',
                         html_text, re.S):
        name = strip_tags(m.group(1)).strip()
        body = strip_tags(m.group(2)).strip()
        if name and body:
            secs[name] = body
    out["sections"] = secs
    out["overview"] = secs.get("사업개요", "")
    out["applyMethod"] = secs.get("사업신청 방법", "") or secs.get("신청방법", "")
    out["contact"] = secs.get("문의처", "")
    period = ""
    m = re.search(r'<span class="s_title">신청기간</span>\s*<div class="txt"[^>]*>(.*?)</div>',
                  html_text, re.S)
    if m:
        period = strip_tags(m.group(1))
    out["deadlineText"] = period

    # 첨부파일 + 토큰
    attaches = []
    for m in re.finditer(r'<div class="file_name">(.*?)</div>.*?<a href="(/cmm/fms/fileDown\.do[^"]+)"',
                         html_text, re.S):
        name = strip_tags(m.group(1)).strip()
        url = urljoin("https://www.bizinfo.go.kr", html.unescape(m.group(2)))
        attaches.append({"name": name, "url": url})
    out["attachments"] = attaches

    m = re.search(r'id="barogagi"[^>]*href="([^"]+)"', html_text)
    if m:
        out["sourceUrl"] = html.unescape(m.group(1))

    # 첨부 문서 우선순위: hwpx > pdf > (hwp는 변환 불가)
    all_text = "\n".join(secs.values())
    best = ""
    for a in attaches[:4]:
        low = a["name"].lower()
        if not (low.endswith((".hwpx", ".pdf"))):
            continue
        ext = "hwpx" if low.endswith(".hwpx") else "pdf"
        data = http_get(a["url"], cache_key=f"bizfile_{key}_{_stable_key(a['name'])}",
                        ext=ext, binary=True, timeout=25)
        if data:
            t = text_from_attachment(a["name"], data)
            if len(t) > len(best):
                best = t
        time.sleep(0.2)
    out["allText"] = all_text
    if best:
        f = extract_fields_from_text(best)
        out["eligibility"] = f["eligibility"]
        out["documents"] = f["documents"]
        out["attachOverview"] = f["overview"]
        out["deadlineText"] = out["deadlineText"] or f["deadlineText"]
        out["prerequisiteEdu"] = f["prerequisiteEdu"]
        out["allText"] = all_text + "\n" + best[:8000]
        if not out["overview"]:
            out["overview"] = f["overview"]
        if not out["applyMethod"]:
            out["applyMethod"] = f["applyMethod"]
    else:
        out["eligibility"] = ""
        out["documents"] = []
    return out


# ----------------------------------------------------------------------------
# 5) 과기정통부 · 중기부 산하기관 공개 게시판
# ----------------------------------------------------------------------------
# 2026-11-28 조사(research/경영지도사-앱-검토/산하기관-공고-조사-2026-11-28.md)에서
# requests 단독 수집이 가능하다고 실측된 기관만 붙였다. 로그인·대기열·JS 렌더가
# 필요한 KOSME·혁신바우처(mssmiv)·IITP·SEMAS 는 제외했다.

DETAIL_PRIORITY_RE = re.compile(
    r"(전문가|평가\s?위원|심의\s?위원|자문|위원단|예비위원|심사|평가단|멘토|컨설턴트|강사|고문|"
    r"상담위원|수행기관|운영기관|공급기업|위탁|용역|입찰|경영지도사|지도사|컨설팅|pool|"
    r"AX|AI|인공지능|디지털|데이터|스마트|조사원|위원\s*모집|위원\s*후보)")


def region_text(html_text: str, start_markers: List[str], end_markers: List[str],
                limit: int = 40000) -> str:
    """게시판 상세 HTML 에서 본문 구간만 잘라 텍스트로 만든다."""
    for sm in start_markers:
        i = html_text.find(sm)
        if i < 0:
            continue
        prev = html_text.rfind("<", 0, i)
        if prev >= 0:
            i = prev   # 잘린 태그 복원
        seg = html_text[i:]
        cut = len(seg)
        for em in end_markers:
            j = seg.find(em, 10)
            if 0 < j < cut:
                cut = j
        # 끝을 태그 중간에서자르면 '<ul' 같은 조각이 글로 남는다 → 태그 시작으로 되돌린다
        prev_tag = seg.rfind("<", 0, cut)
        if prev_tag > 0:
            cut = prev_tag
        return strip_tags(seg[:cut])[:limit]
    return ""


def pick_detail_targets(items: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    """제목이 전문가·수행기관·AX 쪽인 공고를 먼저 상세 수집한다."""
    pri = [it for it in items if DETAIL_PRIORITY_RE.search(it["title"])]
    rest = [it for it in items if not DETAIL_PRIORITY_RE.search(it["title"])]
    return (pri + rest)[:limit]


def _edu_from(rec: Dict[str, Any], board: str) -> Optional[Dict[str, Any]]:
    if not re.search(r"(교육|양성|아카데미|연수)", rec["title"]):
        return None
    return {
        "id": "edu:" + rec["id"], "noticeId": rec["id"], "title": rec["title"],
        "org": rec["org"], "url": rec["url"], "source": rec["sourceLabel"],
        "board": board, "date": rec.get("postedAt"), "periodEnd": rec.get("applyEnd"),
        "summary": shorten(rec.get("summary") or "", 180),
        "tags": [rec["sourceLabel"]] + rec.get("axTags", []),
        "isCourse": is_course_title(rec["title"]),
    }


def add_notice(notices: List[Dict[str, Any]], educations: List[Dict[str, Any]],
               rec: Dict[str, Any], body_text: str = "") -> bool:
    """필드 보강 → 분류 → 중복 확인 후 추가. 새로 추가되면 True."""
    f = extract_fields_from_text(body_text) if body_text else {}
    if not rec.get("summary"):
        rec["summary"] = f.get("overview") or shorten(body_text, 300)
    if not rec.get("eligibility"):
        rec["eligibility"] = f.get("eligibility") or ""
    if not rec.get("documents"):
        rec["documents"] = f.get("documents") or []
    if not rec.get("applyMethod"):
        rec["applyMethod"] = f.get("applyMethod") or ""
    if body_text and not rec.get("deadlineText"):
        rec["deadlineText"] = f.get("deadlineText") or ""
    rec["prerequisiteEdu"] = bool(f.get("prerequisiteEdu"))
    rec["hasDetail"] = bool(body_text)
    if not body_text:
        rec["detailNote"] = rec.get("detailNote") or "목록 정보만 수집 · 본문은 원문 확인"

    resolve_deadline(rec, body_text)
    classify(rec)
    if any(n["id"] == rec["id"] for n in notices):
        return False
    notices.append(rec)
    edu = _edu_from(rec, rec.get("board") or "공고")
    if edu:
        educations.append(edu)
    return True


def _new_rec(source: str, label: str, board: str, org: str, title: str, url: str, **kw) -> Dict[str, Any]:
    rec: Dict[str, Any] = {
        "id": kw.pop("rid", f"{source}:{_stable_key(url)}"),
        "source": source, "sourceLabel": label, "board": board, "org": org,
        "title": title, "url": url,
        "postedAt": kw.pop("posted", None), "applyStart": kw.pop("start", None),
        "applyEnd": kw.pop("end", None), "deadlineText": kw.pop("deadline_text", ""),
        "summary": kw.pop("summary", ""), "eligibility": kw.pop("eligibility", ""),
        "documents": kw.pop("documents", []), "applyMethod": kw.pop("apply_method", ""),
        "contact": kw.pop("contact", ""), "attachments": kw.pop("attachments", []),
        "category": kw.pop("category", ""), "hasDetail": False, "detailNote": "",
        "prerequisiteText": "", "prerequisiteEdu": False,
    }
    rec.update(kw)
    return rec


# --- NIPA 정보통신산업진흥원 --------------------------------------------------
NIPA_BOARDS = [("/home/2-2", "사업공고", "biz"), ("/home/2-3", "입찰", "bid"), ("/home/2-1", "공지", "notice")]


def collect_nipa(notices, educations, fast: bool, pages: int = 3, detail_limit: int = 18) -> int:
    log("  · NIPA 사업공고·입찰·공지 …")
    added = 0
    for path, label, pid in NIPA_BOARDS:
        items = []
        for pg in range(1, pages + 1):
            url = "https://www.nipa.kr" + path + (f"?curPage={pg}" if pg > 1 else "")
            h = http_get(url, cache_key=f"nipa_{pid}_{pg}")
            if not h:
                break
            found = 0
            for row in re.split(r"<tr[^>]*>", h):
                m = re.search(r'<a href="(/home/\d+-\d+/(\d+))"[^>]*>\s*(?:<!--.*?-->\s*)?(.*?)</a>', row, re.S)
                if not m:
                    continue
                href, nid, raw_title = m.groups()
                title = strip_tags(raw_title)
                if not title:
                    continue
                per = re.search(r"신청기간\s*:\s*([^<]+)", row)
                bcos = [b.strip() for b in re.findall(r'<span class="bco">\s*([^<]*?)\s*</span>', row)]
                posted = next((smart_date(b) for b in bcos if smart_date(b)), None)
                if not posted:
                    # 입찰공고 목록은 마지막 칸에 작성일만 있다
                    dm = re.search(r'<td class="">\s*(20\d{2}-\d{2}-\d{2})\s*</td>', row)
                    posted = smart_date(dm.group(1)) if dm else None
                writer = next((b for b in bcos if b and not smart_date(b)), "")
                if not writer:
                    wm = re.search(r'<td class="">\s*([가-힣]{2,5})\s*</td>', row)
                    writer = wm.group(1) if wm else ""
                start = end = None
                if per:
                    ds = re.findall(r"20\d{2}-\d{2}-\d{2}", per.group(1))
                    if ds:
                        start, end = ds[0], ds[-1]
                items.append({"nid": nid, "title": title, "href": href, "writer": writer,
                              "posted": posted, "start": start, "end": end})
                found += 1
            if found < 8:
                break
            time.sleep(0.25)
        log(f"      {label} {len(items)}건")
        targets = {it["nid"] for it in ([] if fast else pick_detail_targets(items, detail_limit))}
        for it in items:
            body = ""
            if it["nid"] in targets and not over_budget():
                d = http_get("https://www.nipa.kr" + it["href"], cache_key=f"nipa_view_{it['nid']}")
                if d:
                    pm = re.search(r"신청기간\s*:\s*(20\d{2}-\d{2}-\d{2}[^<]{0,40})", d)
                    if pm:
                        ds = re.findall(r"20\d{2}-\d{2}-\d{2}", pm.group(1))
                        if ds:
                            it["start"] = ds[0]
                            if len(ds) > 1:
                                it["end"] = ds[-1]
                    body = region_text(d, ['class="tc bg_lightgray">내용</td>',
                                          'id="BSNS_ANNC_CONT', '<td colspan="5">'],
                                       ["<tr>", "<!-- 댓글", "satisfaction"])
                    atts = [{"name": strip_tags(nm).strip(),
                             "url": urljoin("https://www.nipa.kr", html.unescape(u))}
                            for u, nm in re.findall(
                                r'<a href="(/comm/getFile\?[^"]+)"[^>]*>\s*([^<(]+?)\s*\(파일크기', d)]
                else:
                    atts = []
                time.sleep(0.25)
            else:
                atts = []
            rec = _new_rec("nipa", "NIPA", label, "정보통신산업진흥원", it["title"],
                           "https://www.nipa.kr" + it["href"], rid=f"nipa:{it['nid']}",
                           posted=it["posted"], start=it["start"], end=it["end"],
                           contact=it["writer"], attachments=atts)
            if add_notice(notices, educations, rec, body):
                added += 1
    return added


# --- NIA 한국지능정보사회진흥원 ------------------------------------------------
NIA_BOARDS = [("99835", "공지"), ("78336", "입찰")]


def collect_nia(notices, educations, fast: bool, pages: int = 2, detail_limit: int = 16) -> int:
    log("  · NIA 공지·입찰 …")
    added = 0
    for cb, label in NIA_BOARDS:
        items = []
        for pg in range(1, pages + 1):
            url = (f"https://www.nia.or.kr/site/nia_kor/ex/bbs/List.do?cbIdx={cb}"
                   + (f"&pageIndex={pg}" if pg > 1 else ""))
            h = http_get(url, cache_key=f"nia_{cb}_{pg}")
            if not h:
                break
            found = 0
            for chunk in re.split(r'<li class="[^"]*">', h):
                m = re.search(r"doBbsFView\('\d+','(\d+)'", chunk)
                if not m:
                    continue
                bid = m.group(1)
                tm = re.search(r'title="([^"]+?)(?:-첨부파일 있음)?"', chunk)
                title = strip_tags(tm.group(1)) if tm else ""
                if not title:
                    continue
                dm = re.search(r"<em>(20\d{2}\.\d{2}\.\d{2})</em>", chunk)
                items.append({"bid": bid, "title": title, "posted": smart_date(dm.group(1)) if dm else None})
                found += 1
            if found < 8:
                break
            time.sleep(0.25)
        log(f"      {label} {len(items)}건")
        targets = {it["bid"] for it in ([] if fast else pick_detail_targets(items, detail_limit))}
        for it in items:
            body, atts, start, end, deadline_text = "", [], None, None, ""
            if it["bid"] in targets and not over_budget():
                d = http_get(
                    f"https://www.nia.or.kr/site/nia_kor/ex/bbs/View.do?cbIdx={cb}&bcIdx={it['bid']}&parentSeq={it['bid']}",
                    cache_key=f"nia_view_{cb}_{it['bid']}")
                if d:
                    body = region_text(d, ['<div class="con_area">'],
                                       ['<div class="fileNew_area"', '<div class="sns_area"'])
                    pm = re.search(r"(?:신청|접수|모집)\s*기간\s*[:：]\s*([^\n]{0,80})", body)
                    if pm:
                        deadline_text = shorten(pm.group(0), 80)
                        ds = re.findall(r"20\d{2}\.\s*\d{1,2}\.\s*\d{1,2}", pm.group(1))
                        if ds:
                            start, end = smart_date(ds[0]), smart_date(ds[-1])
                    atts = [{"name": strip_tags(nm).strip(),
                             "url": urljoin("https://www.nia.or.kr", html.unescape(u))}
                            for u, nm in re.findall(
                                r'<a href="(/common/board/Download\.do[^"]+)"[^>]*>([^<]+)</a>', d)][:6]
                time.sleep(0.25)
            rec = _new_rec("nia", "NIA", label, "한국지능정보사회진흥원", it["title"],
                           f"https://www.nia.or.kr/site/nia_kor/ex/bbs/View.do?cbIdx={cb}&bcIdx={it['bid']}&parentSeq={it['bid']}",
                           rid=f"nia:{cb}:{it['bid']}", posted=it["posted"], start=start, end=end,
                           deadline_text=deadline_text, attachments=atts)
            if add_notice(notices, educations, rec, body):
                added += 1
    return added


# --- KISA 한국인터넷진흥원 ----------------------------------------------------
KISA_BOARDS = [("401", "공지"), ("403", "입찰")]


def collect_kisa(notices, educations, fast: bool, pages: int = 2, detail_limit: int = 14) -> int:
    log("  · KISA 공지·입찰 …")
    added = 0
    for bd, label in KISA_BOARDS:
        items = []
        for pg in range(1, pages + 1):
            url = f"https://www.kisa.or.kr/{bd}" + (f"?page={pg}" if pg > 1 else "")
            h = http_get(url, cache_key=f"kisa_{bd}_{pg}")
            if not h:
                break
            for chunk in re.split(r"<tr[^>]*>", h):
                m = re.search(rf'<a href="(/{bd}/form\?postSeq=(\d+)[^"]*)"[^>]*>(.*?)</a>', chunk, re.S)
                if not m:
                    continue
                href, pid, raw = m.groups()
                title = strip_tags(raw)
                dm = re.search(r'<td class="date">\s*([\d\-\.]+)\s*</td>', chunk)
                items.append({"pid": pid, "title": title, "href": html.unescape(href),
                              "posted": smart_date(dm.group(1)) if dm else None})
            # 상단 고정 공지(실제 상시 모집) — 목록 표 밖에 있는 경우
            for pm in re.finditer(r'<p class="nor[^"]*">(.*?)</p>', h, re.S):
                seg = pm.group(1)
                am = re.search(rf'href="(/{bd}/form\?postSeq=(\d+)[^"]*)"', seg)
                if not am:
                    continue
                title = strip_tags(re.sub(r'<a[^>]*>.*?</a>', '', seg))
                title = re.sub(r"^\s*\[공지\]\s*", "", title).strip()
                if title and not any(x["pid"] == am.group(2) for x in items):
                    items.insert(0, {"pid": am.group(2), "title": title,
                                     "href": f"/{bd}/form?postSeq={am.group(2)}", "posted": None})
            time.sleep(0.25)
        log(f"      {label} {len(items)}건")
        targets = {it["pid"] for it in ([] if fast else pick_detail_targets(items, detail_limit))}
        for it in items:
            body, atts, contact, start, end, deadline_text = "", [], "", None, None, ""
            if it["pid"] in targets and not over_budget():
                d = http_get(urljoin("https://www.kisa.or.kr", it["href"]),
                             cache_key=f"kisa_view_{bd}_{it['pid']}")
                if d:
                    tm = re.search(r'<div class="board_detail_info">\s*<h2>(.*?)</h2>', d, re.S)
                    if tm:
                        it["title"] = strip_tags(tm.group(1)) or it["title"]
                    body = region_text(d, ['<div class="board_detail_contents">'],
                                       ['<!-- 공공누리', '<div class="board_detail_attach"'])
                    dept = re.search(r"<dt>담당부서</dt>\s*<dd>(.*?)</dd>", d, re.S)
                    tel = re.search(r"<dt>전화</dt>\s*<dd>(.*?)</dd>", d, re.S)
                    reg = re.search(r"<dt>등록일</dt>\s*<dd>(.*?)</dd>", d, re.S)
                    contact = " ".join(strip_tags(x.group(1)) for x in (dept, tel) if x)
                    if reg:
                        it["posted"] = smart_date(strip_tags(reg.group(1))) or it["posted"]
                    pm = re.search(r"(?:신청|접수|모집)\s*기간\s*[:：]?\s*([^\n]{0,60})", body)
                    if pm:
                        deadline_text = shorten(pm.group(0), 60)
                        ds = re.findall(r"20\d{2}[\.\-/]\s*\d{1,2}[\.\-/]\s*\d{1,2}", pm.group(1))
                        if ds:
                            start, end = smart_date(ds[0]), smart_date(ds[-1])
                    atts = [{"name": strip_tags(nm).strip(), "url": ""}
                            for nm in re.findall(r'fnPostAttachDownload\([^)]*\)[^>]*>([^<]+)</a>', d)][:6]
                time.sleep(0.25)
            rec = _new_rec("kisa", "KISA", label, "한국인터넷진흥원", it["title"],
                           urljoin("https://www.kisa.or.kr", it["href"]),
                           rid=f"kisa:{bd}:{it['pid']}", posted=it["posted"], start=start, end=end,
                           deadline_text=deadline_text, contact=contact, attachments=atts)
            if add_notice(notices, educations, rec, body):
                added += 1
    return added


# --- KDATA 한국데이터산업진흥원 ------------------------------------------------
KDATA_BOARDS = [("notice_01", "공지"), ("promotion_01", "새소식")]


def collect_kdata(notices, educations, fast: bool, pages: int = 2, detail_limit: int = 12) -> int:
    log("  · KDATA 공지·새소식 …")
    added = 0
    for bd, label in KDATA_BOARDS:
        items = []
        for pg in range(1, pages + 1):
            url = f"https://www.kdata.or.kr/kr/board/{bd}/boardList.do" + (f"?pageIndex={pg}" if pg > 1 else "")
            h = http_get(url, cache_key=f"kdata_{bd}_{pg}", verify=False)
            if not h:
                break
            found = 0
            for chunk in re.split(r"<li onclick=\"fnLinkView", h)[1:]:
                m = re.match(r"\('(\d+)'\)", chunk)
                if not m:
                    continue
                tid = m.group(1)
                tm = re.search(r'<p class="tit">\s*<a[^>]*>(.*?)</a>', chunk, re.S)
                dm = re.search(r'<p class="date">\s*([\d\-\.]+)\s*</p>', chunk)
                if not tm:
                    continue
                kd_title = re.sub(r"^\s*제목\s*[:：]?\s*", "", strip_tags(tm.group(1))).strip()
                items.append({"tid": tid, "title": kd_title,
                              "posted": smart_date(dm.group(1)) if dm else None})
                found += 1
            if found < 8:
                break
            time.sleep(0.25)
        log(f"      {label} {len(items)}건")
        targets = {it["tid"] for it in ([] if fast else pick_detail_targets(items, detail_limit))}
        for it in items:
            body, atts, deadline_text = "", [], ""
            if it["tid"] in targets and not over_budget():
                d = http_get(f"https://www.kdata.or.kr/kr/board/{bd}/boardView.do?bbsIdx={it['tid']}",
                             cache_key=f"kdata_view_{bd}_{it['tid']}", verify=False)
                if d:
                    body = region_text(d, ['<div class="bbs_view">'],
                                       ['<div class="no_prev_next"', "<div class=\"prev\""])
                    pm = re.search(r"(?:공개|신청|접수|모집)\s*기간\s*[:：]?\s*([^\n]{0,60})", body)
                    if pm:
                        deadline_text = shorten(pm.group(0), 60)
                    atts = [{"name": nm, "url": ""}
                            for nm in re.findall(r'<a href="/fileDownload[^"]*"[^>]*>([^<]+)</a>', d)][:5]
                time.sleep(0.25)
            rec = _new_rec("kdata", "KDATA", label, "한국데이터산업진흥원", it["title"],
                           f"https://www.kdata.or.kr/kr/board/{bd}/boardView.do?bbsIdx={it['tid']}",
                           rid=f"kdata:{bd}:{it['tid']}", posted=it["posted"],
                           deadline_text=deadline_text, attachments=atts)
            if add_notice(notices, educations, rec, body):
                added += 1
    return added


# --- TIPA 중소기업기술정보진흥원 (입찰 마감일은 첨부 공고서 PDF) ------------------
TIPA_BOARDS = [("s040101", "공지"), ("s040305", "입찰")]


def tipa_pdf_deadline(url: str, key: str) -> Tuple[str, Optional[str]]:
    data = http_get(url, cache_key=f"tipapdf_{key}", ext="pdf", binary=True, timeout=40)
    if not data:
        return "", None
    txt = text_from_pdf(data, max_pages=6)
    for pat in (r"마감\s*일\s*시?[^\n]{0,30}?(20\d{2}[./]\s*\d{1,2}[./]\s*\d{1,2}[^\n]{0,12})",
                r"(?:입찰서|제안서)\s*제출[^\n]{0,40}?(20\d{2}[./]\s*\d{1,2}[./]\s*\d{1,2}[^\n]{0,12})",
                r"제출\s*기한[^\n]{0,30}?(20\d{2}[./]\s*\d{1,2}[./]\s*\d{1,2})"):
        m = re.search(pat, txt)
        if m:
            return shorten(re.sub(r"\s+", " ", m.group(0)), 80), smart_date(m.group(1))
    return "", None


def collect_tipa(notices, educations, fast: bool, pages: int = 2, detail_limit: int = 14) -> int:
    log("  · TIPA 공지·입찰(PDF 마감일) …")
    added = 0
    for bd, label in TIPA_BOARDS:
        items = []
        for pg in range(1, pages + 1):
            url = f"https://www.tipa.or.kr/{bd}" + (f"?page={pg}" if pg > 1 else "")
            h = http_get(url, cache_key=f"tipa_{bd}_{pg}")
            if not h:
                break
            found = 0
            for chunk in re.split(r"<tr[^>]*>", h):
                m = re.search(rf"<a href='(/{bd}/view/id/(\d+))' title=\"([^\"]*)\"", chunk)
                if not m:
                    continue
                href, tid, title = m.groups()
                dm = re.search(r"<td data-brl-flag=\"3\" >\s*(20\d{2}\.\d{2}\.\d{2})\s*</td>", chunk)
                items.append({"tid": tid, "title": strip_tags(title), "href": href,
                              "posted": smart_date(dm.group(1)) if dm else None})
                found += 1
            if found < 8:
                break
            time.sleep(0.25)
        log(f"      {label} {len(items)}건")
        targets = {it["tid"] for it in ([] if fast else pick_detail_targets(items, detail_limit))}
        for it in items:
            body, atts, deadline_text, end, contact = "", [], "", None, ""
            if it["tid"] in targets and not over_budget():
                d = http_get("https://www.tipa.or.kr" + it["href"],
                             cache_key=f"tipa_view_{bd}_{it['tid']}")
                if d:
                    tm = re.search(r'<td colspan="6" class="post-title">\s*(.*?)\s*</td>', d, re.S)
                    if tm:
                        it["title"] = strip_tags(tm.group(1)) or it["title"]
                    body = region_text(d, ['<div class="bbs-html">'], ['<div class="board_downloader"', "<div class=\"clearfix"])
                    for u, nm in re.findall(r'<a href="(/' + bd + r'/file_down/id/[^"]+)"[^>]*>([^<]+)</a>', d):
                        atts.append({"name": strip_tags(nm).strip(),
                                     "url": urljoin("https://www.tipa.or.kr", html.unescape(u))})
                    if bd == "s040305":
                        pdfs = [a for a in atts if a["name"].lower().endswith(".pdf")]
                        pdfs.sort(key=lambda a: 0 if re.search(r"공고서", a["name"]) else 1)
                        if pdfs:
                            deadline_text, end = tipa_pdf_deadline(
                                pdfs[0]["url"], f"{it['tid']}_{_stable_key(pdfs[0]['name'])}")
                time.sleep(0.25)
            rec = _new_rec("tipa", "TIPA", label, "중소기업기술정보진흥원", it["title"],
                           "https://www.tipa.or.kr" + it["href"], rid=f"tipa:{bd}:{it['tid']}",
                           posted=it["posted"], end=end, deadline_text=deadline_text,
                           contact=contact, attachments=atts)
            if add_notice(notices, educations, rec, body):
                added += 1
    return added


# --- 비즈니스지원단(bizlink, 중기부·중진공 운영) --------------------------------
BIZLINK_QUERIES = ["상담위원", "비즈니스지원단", "전문가", "컨설팅"]


def collect_bizlink(notices, educations, fast: bool, detail_limit: int = 12) -> int:
    log("  · 비즈니스지원단(bizlink) …")
    items: List[Dict[str, Any]] = []
    seen = set()

    def harvest(h: str) -> None:
        for chunk in re.split(r"<tr[^>]*>", h):
            m = re.search(r"goView\('(\d+)'\)\">(.*?)</a>", chunk, re.S)
            if not m:
                continue
            nid, title = m.group(1), strip_tags(m.group(2))
            if not title or nid in seen:
                continue
            dm = re.search(r'<td class="cell4">\s*([\d/]+)\s*</td>', chunk)
            rm = re.search(r'<td class="cell3">\s*([^<]*)\s*</td>', chunk)
            posted = smart_date(dm.group(1)) if dm else None
            if posted and posted < "2025-07-01":
                continue    # 오래된 공지·안내문은 보지 않는다
            seen.add(nid)
            items.append({"nid": nid, "title": title, "posted": posted,
                          "writer": strip_tags(rm.group(1)) if rm else ""})

    base = "https://www.smes.go.kr/bizlink/board/noticeList.do"
    h = http_get(base, cache_key="bizlink_list") or ""
    harvest(h)
    for k, q in enumerate(BIZLINK_QUERIES):
        try:
            r = SESSION.post(base, data={"boardCd": "notice", "searchKey": "title",
                                         "searchString": q, "page": "1", "endRow": "15"}, timeout=30)
            if r.status_code == 200:
                harvest(r.text)
                with open(cache_path(f"bizlink_q{k}"), "w", encoding="utf-8") as f:
                    f.write(r.text)
        except Exception as e:
            log(f"    ! bizlink 검색 실패 {q} :: {e}")
        time.sleep(0.3)
    log(f"      목록 {len(items)}건")

    targets = {it["nid"] for it in ([] if fast else pick_detail_targets(items, detail_limit))}
    added = 0
    for it in items:
        body, atts = "", []
        if it["nid"] in targets and not over_budget():
            d = http_get(f"https://www.smes.go.kr/bizlink/board/noticeView.do?notiSeq={it['nid']}",
                         cache_key=f"bizlink_view_{it['nid']}")
            if d:
                body = region_text(d, ["<th scope=\"row\">등록일</th>"], ["<th scope=\"row\">첨부파일</th>", "<div id=\"commentList\""])
                atts = [{"name": nm, "url": ""} for nm in
                        re.findall(r'fileDownLoad\([^)]*\)[^>]*>([^<]+)</a>', d)][:5]
                dm = re.search(r"<th scope=\"row\">등록일</th>\s*<td>\s*(20\d{2}/\d{2}/\d{2})", d)
                if dm:
                    it["posted"] = smart_date(dm.group(1)) or it["posted"]
            time.sleep(0.25)
        rec = _new_rec("bizlink", "비즈니스지원단", "공지", "중소벤처기업부 비즈니스지원단",
                       it["title"], f"https://www.smes.go.kr/bizlink/board/noticeView.do?notiSeq={it['nid']}",
                       rid=f"bizlink:{it['nid']}", posted=it["posted"], contact=it["writer"],
                       attachments=atts)
        if add_notice(notices, educations, rec, body):
            added += 1
    return added


# --- KIBO 기술보증기금 -------------------------------------------------------
def collect_kibo(notices, educations, fast: bool, pages: int = 2, detail_limit: int = 12) -> int:
    log("  · KIBO 공지 …")
    items = []
    for pg in range(1, pages + 1):
        url = "https://www.kibo.or.kr/main/board/boardType01.do?mode=list" + (f"&article.offset={(pg-1)*10}&articleLimit=10" if pg > 1 else "")
        h = http_get(url, cache_key=f"kibo_{pg}")
        if not h:
            break
        for chunk in re.split(r"<tr[^>]*>", h):
            m = re.search(r'<a href="\?mode=view&amp;articleNo=(\d+)[^"]*" title="([^"]*?)(?: 자세히 보기)?"', chunk)
            if not m:
                continue
            dm = re.search(r'<span class="b-date">\s*([\d\-]+)\s*</span>', chunk)
            items.append({"aid": m.group(1), "title": strip_tags(m.group(2)),
                          "posted": smart_date(dm.group(1)) if dm else None})
        time.sleep(0.25)
    # 중복 제거
    seen, uniq = set(), []
    for it in items:
        if it["aid"] in seen:
            continue
        seen.add(it["aid"])
        uniq.append(it)
    items = uniq
    log(f"      공지 {len(items)}건")
    targets = {it["aid"] for it in ([] if fast else pick_detail_targets(items, detail_limit))}
    added = 0
    for it in items:
        body, atts = "", []
        if it["aid"] in targets and not over_budget():
            d = http_get(f"https://www.kibo.or.kr/main/board/boardType01.do?mode=view&articleNo={it['aid']}",
                         cache_key=f"kibo_view_{it['aid']}")
            if d:
                body = region_text(d, ['<div class="fr-view">'], ['<div class="b-pager-box"'])
                atts = [{"name": strip_tags(nm).strip(), "url": ""} for nm in
                        re.findall(r'class="file-down-btn[^"]*"[^>]*>\s*([^<]+?)\s*</a>', d, re.S)][:6]
            time.sleep(0.25)
        rec = _new_rec("kibo", "KIBO", "공지", "기술보증기금", it["title"],
                       f"https://www.kibo.or.kr/main/board/boardType01.do?mode=view&articleNo={it['aid']}",
                       rid=f"kibo:{it['aid']}", posted=it["posted"], attachments=atts)
        if add_notice(notices, educations, rec, body):
            added += 1
    return added


# --- KODMA 한국중소벤처기업유통원 ----------------------------------------------
KODMA_BOARDS = [("bbs", "2409240028", "공지"), ("bid", "2409240030", "입찰")]


def collect_kodma(notices, educations, fast: bool, detail_limit: int = 10) -> int:
    log("  · KODMA 공지·입찰 …")
    added = 0
    for path, key, label in KODMA_BOARDS:
        h = http_get(f"https://www.kodma.or.kr/{path}/list.do?key={key}", cache_key=f"kodma_{path}")
        if not h:
            continue
        items, seen = [], set()
        for chunk in re.split(r'<div class="list-row">', h)[1:]:
            m = re.search(r"goView\('(\d+)'\)\">(.*?)</a>", chunk, re.S)
            if not m:
                continue
            sid, title = m.group(1), strip_tags(m.group(2))
            if not title or sid in seen:
                continue
            seen.add(sid)
            dm = re.search(r'<div class="date">\s*([\d\-\.]+)\s*</div>', chunk)
            prog = "마감" if 'class="end"' in chunk else ""
            items.append({"sid": sid, "title": title,
                          "posted": smart_date(dm.group(1)) if dm else None, "prog": prog})
        log(f"      {label} {len(items)}건")
        targets = {it["sid"] for it in ([] if fast else pick_detail_targets(items, detail_limit))}
        for it in items:
            body, atts, end = "", [], None
            if it["sid"] in targets and not over_budget():
                d = http_get(f"https://www.kodma.or.kr/{path}/view.do?key={key}&pstSn={it['sid']}",
                             cache_key=f"kodma_view_{path}_{it['sid']}")
                if d:
                    body = region_text(d, ['<div class="view-cont">'],
                                       ['<div class="view-file"', "<div class=\"board-paging", "<div class=\"cmt"])
                    tm = re.search(r'<p class="tit">(.*?)</p>', d, re.S)
                    if tm:
                        it["title"] = strip_tags(tm.group(1)) or it["title"]
                    pm = re.search(r"(?:모집|접수|신청|공고)\s*기간\s*[:：]?\s*([^\n]{0,60})", body)
                    if pm:
                        ds = re.findall(r"(?:20)?\d{2}\.\s*\d{1,2}\.\s*\d{1,2}", pm.group(1))
                time.sleep(0.25)
            rec = _new_rec("kodma", "KODMA", label, "한국중소벤처기업유통원", it["title"],
                           f"https://www.kodma.or.kr/{path}/view.do?key={key}&pstSn={it['sid']}",
                           rid=f"kodma:{path}:{it['sid']}", posted=it["posted"], end=end, attachments=atts)
            if add_notice(notices, educations, rec, body):
                added += 1
    return added


# --- 대·중소기업·농어업협력재단 -------------------------------------------------
def collect_winwin(notices, educations, fast: bool, detail_limit: int = 10) -> int:
    log("  · 대·중소기업·농어업협력재단 사업공고 …")
    h = http_get("https://www.win-win.or.kr/kr/board/notice_enter/boardList.do", cache_key="winwin_list")
    if not h:
        return 0
    items, seen = [], set()
    for chunk in re.split(r"<li onclick=\"location.href='", h)[1:]:
        m = re.match(r"([^']*bbsIdx=(\d+)[^']*)'", chunk)
        if not m:
            continue
        href, bid = m.group(1), m.group(2)
        if bid in seen:
            continue
        body_chunk = chunk.split("</li>", 1)[0]
        tm = re.search(r'class="w03 b_tit">.*?<a[^>]*>(.*?)</a>', body_chunk, re.S)
        if not tm:
            continue
        title = strip_tags(tm.group(1))
        if not title:
            continue
        seen.add(bid)
        pm = re.search(r'class="w04_date">\s*([^<]*)\s*</p>', body_chunk)
        per = strip_tags(pm.group(1)) if pm else ""
        ds = re.findall(r"\d{2}\.\d{1,2}\.\d{1,2}", per)
        start = end = None
        if len(ds) >= 2:
            start = smart_date("20" + ds[0])
            end = smart_date("20" + ds[-1])
        state = ""
        sm = re.search(r'class="busi_cate\d+">([^<]+)</span>', body_chunk)
        if sm:
            state = strip_tags(sm.group(1))
        items.append({"bid": bid, "title": title, "href": "/kr/board/notice_enter/" + href.split("/kr/board/notice_enter/")[-1],
                      "start": start, "end": end, "state": state, "per": per})
    log(f"      사업공고 {len(items)}건")
    targets = {it["bid"] for it in ([] if fast else pick_detail_targets(items, detail_limit))}
    added = 0
    for it in items:
        body, atts = "", []
        if it["bid"] in targets and not over_budget():
            d = http_get("https://www.win-win.or.kr" + it["href"], cache_key=f"winwin_view_{it['bid']}")
            if d:
                body = region_text(d, ['<div class="cont_bbs"'], ['<div class="board_bottom', "다음글", "<div class=\"reply"])
                atts = [{"name": strip_tags(nm).strip(),
                         "url": urljoin("https://www.win-win.or.kr", html.unescape(u))}
                        for u, nm in re.findall(r'<a href="(/fileDownload\.do[^"]+)"[^>]*>([^<]+)</a>', d)][:5]
            time.sleep(0.25)
        rec = _new_rec("winwin", "협력재단", "사업공고", "대·중소기업·농어업협력재단", it["title"],
                       "https://www.win-win.or.kr" + it["href"], rid=f"winwin:{it['bid']}",
                       start=it["start"], end=it["end"], deadline_text=it["per"],
                       attachments=atts, statusText=it["state"])
        if add_notice(notices, educations, rec, body):
            added += 1
    return added


# --- 연구개발특구진흥재단(INNOPOLIS) -------------------------------------------
def collect_innopolis(notices, educations, fast: bool, detail_limit: int = 12) -> int:
    log("  · 연구개발특구진흥재단 사업공고 …")
    h = http_get("https://www.innopolis.or.kr/newBusiness?menuId=MENU01028", cache_key="innopolis_list")
    if not h:
        return 0
    items, seen = [], set()
    for m in re.finditer(
            r'<a href="(/board/view\?menuId=MENU00319[^"]*linkId=(\d+))">\s*<div class="business-city-contents">(.*?)</div>\s*</a>',
            h, re.S):
        href, lid, inner = m.groups()
        if lid in seen:
            continue
        tm = re.search(r'class="title">(.*?)</strong>', inner, re.S)
        if not tm:
            continue
        title = strip_tags(tm.group(1))
        dm = re.search(r'class="date">([^<]*)</span>', inner)
        sm = re.search(r'class="state[^"]*">([^<]*)</span>', inner)
        per = strip_tags(dm.group(1)) if dm else ""
        ds = re.findall(r"20\d{2}-\d{2}-\d{2}", per)
        seen.add(lid)
        items.append({"lid": lid, "title": title, "href": html.unescape(href), "per": per,
                      "start": smart_date(ds[0]) if ds else None,
                      "end": smart_date(ds[-1]) if len(ds) > 1 else None,
                      "state": strip_tags(sm.group(1)) if sm else ""})
    log(f"      사업공고 {len(items)}건")
    targets = {it["lid"] for it in ([] if fast else pick_detail_targets(items, detail_limit))}
    added = 0
    for it in items:
        body, atts = "", []
        if it["lid"] in targets and not over_budget():
            d = http_get(urljoin("https://www.innopolis.or.kr", it["href"]),
                         cache_key=f"inno_view_{it['lid']}")
            if d:
                body = region_text(d, ['<article class="board-view"'], ['<div class="prev-next"', "<div class=\"btn-wrap"])
                atts = [{"name": nm.strip(), "url": ""} for nm in
                        re.findall(r'>([^<>]{4,120}\.(?:hwp|hwpx|pdf|zip))\s*\(', d)][:5]
            time.sleep(0.25)
        rec = _new_rec("innopolis", "특구진흥재단", "사업공고", "연구개발특구진흥재단", it["title"],
                       urljoin("https://www.innopolis.or.kr", it["href"]), rid=f"innopolis:{it['lid']}",
                       start=it["start"], end=it["end"], deadline_text=it["per"],
                       attachments=atts, statusText=it["state"])
        if add_notice(notices, educations, rec, body):
            added += 1
    return added


# ----------------------------------------------------------------------------
# 6) 서울경제진흥원(SBA, sba.seoul.kr)
# ----------------------------------------------------------------------------
# 2026-11-28 확인: 메인 누리집은 XpressEngine + ASP.NET(WebForms). 게시판 목록은
#   · 사업신청(접수중/전체사업) : 서버 렌더 표(GridView) — 유형·사업명·접수일정
#   · 공지사항 : POST /Pages/CustomerCenter/Notice.aspx/GetData_notice (JSON)
#   · 상세 본문: POST /Pages/CustomerCenter/NoticeDetail.aspx/GetData_notice_detail
# 로그인·JS 렌더 없이 requests 로 그대로 받아진다. 입찰공고 게시판은 2022년에 멈춘
# 안내 페이지(계약정보시스템·나라장터로 이전)라 수집원에서 제외했다.
SBA_BASE = "https://www.sba.seoul.kr"
SBA_AJAX_HEADERS = {
    "User-Agent": UA,
    "Content-Type": "application/json; charset=utf-8",
    "X-Requested-With": "XMLHttpRequest",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Origin": SBA_BASE,
}


def sba_post(path: str, params: Dict[str, Any], referer: str,
             cache_key: str) -> Optional[Dict[str, Any]]:
    p = cache_path(cache_key, "json")
    if os.path.exists(p) and not REFRESH:
        try:
            return json.load(open(p, encoding="utf-8"))
        except Exception:
            pass
    headers = dict(SBA_AJAX_HEADERS, Referer=referer)
    try:
        r = requests.post(SBA_BASE + path, headers=headers,
                          data=json.dumps({"Params": params}, ensure_ascii=False).encode("utf-8"),
                          timeout=30)
        if r.status_code != 200:
            log(f"    ! SBA {path} {r.status_code}")
            return None
        data = r.json()
        with open(p, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        return data
    except Exception as e:
        log(f"    ! SBA {path} 실패 {e}")
        return None


def _sba_posting_rows(html_text: str) -> List[Dict[str, Any]]:
    """사업신청 표(GridView) 한 줄 → 유형·사업명·담당부서·전화·접수기간."""
    rows: List[Dict[str, Any]] = []
    for chunk in re.split(r'<tr class="grid_list tbody"', html_text)[1:]:
        mid = re.search(r'mid=([0-9a-f\-]{36})', chunk)
        if not mid:
            continue
        txt = re.sub(r"\s+", " ", strip_tags(chunk)).strip()
        title_m = re.search(r"유형\s*:\s*\S+\s+(.*?)(?:\s*담당부서\s*:|$)", txt)
        if not title_m or not title_m.group(1).strip():
            continue
        typ_m = re.search(r"유형\s*:\s*(\S+)", txt)
        dept_m = re.search(r"담당부서\s*:\s*(\S+)", txt)
        tel_m = re.search(r"전화번호\s*:\s*([\d\-]{7,})", txt)
        per_m = re.search(r"(20\d{2}-\d{2}-\d{2})\s*~?\s*(20\d{2}-\d{2}-\d{2})", txt)
        rows.append({
            "mid": mid.group(1),
            "title": html.unescape(title_m.group(1)).strip(),
            "type": typ_m.group(1) if typ_m else "",
            "dept": dept_m.group(1) if dept_m else "",
            "tel": tel_m.group(1) if tel_m else "",
            "start": per_m.group(1) if per_m else None,
            "end": per_m.group(2) if per_m else None,
        })
    return rows


def collect_sba(notices: List[Dict[str, Any]], educations: List[Dict[str, Any]],
                fast: bool, notice_pages: int = 3, detail_limit: int = 16) -> int:
    log("  · 서울경제진흥원(SBA) 사업신청·공지 …")
    added = 0

    # --- 1) 사업신청: 접수중 + 전체사업 최근분 (표에 접수기간이 있음)
    seen_mid: Dict[str, Dict[str, Any]] = {}
    for path, key in (("/Pages/BusinessApply/OngoingList.aspx", "sba_ongoing"),
                      ("/Pages/BusinessApply/Posting.aspx", "sba_posting")):
        h = http_get(SBA_BASE + path, cache_key=key)
        if not h:
            continue
        for row in _sba_posting_rows(h):
            prev = seen_mid.get(row["mid"])
            if prev is None or (not prev.get("end") and row.get("end")):
                seen_mid[row["mid"]] = row
        time.sleep(0.25)
    log(f"      사업신청 {len(seen_mid)}건")

    for row in seen_mid.values():
        rec = _new_rec(
            "sba", "SBA", "사업신청", "서울경제진흥원" + (f" {row['dept']}" if row["dept"] else ""),
            row["title"],
            f"{SBA_BASE}/Pages/BusinessApply/PostingDetail.aspx?p=1&mid={row['mid']}",
            rid=f"sba:posting:{row['mid']}", start=row["start"], end=row["end"],
            category=row["type"], contact=" ".join(x for x in [row["dept"], row["tel"]] if x),
            detailNote="SBA 사업신청 목록 정보 · 사업내용·자격요건은 원문 확인",
        )
        resolve_deadline(rec, "")
        if add_notice(notices, educations, rec, ""):
            added += 1

    # --- 2) 공지사항: 목록(JSON) + 본문(JSON) 에서 접수기간 파싱
    ref_list = SBA_BASE + "/Pages/CustomerCenter/Notice.aspx"
    items: List[Dict[str, Any]] = []
    for pg in range(1, (1 if fast else notice_pages) + 1):
        data = sba_post("/Pages/CustomerCenter/Notice.aspx/GetData_notice",
                        {"search_option": "", "search_text": "", "P_PAGE_NUM": str(pg)},
                        ref_list, cache_key=f"sba_notice_list_{pg}")
        if not data:
            continue
        lst = (data.get("d") or {}).get("list") or []
        if not lst:
            break
        for it in lst:
            items.append({
                "bid": it.get("new_boardid"),
                "title": strip_tags(html.unescape(it.get("title") or "")).strip(),
                "posted": smart_date(it.get("write_date")),
                "url": SBA_BASE + (it.get("page_url") or ""),
            })
        time.sleep(0.3)
    log(f"      공지사항 {len(items)}건")

    targets = {it["bid"] for it in ([] if fast else pick_detail_targets(items, detail_limit))}
    ref_detail = SBA_BASE + "/Pages/CustomerCenter/NoticeDetail.aspx"
    for it in items:
        body, atts = "", []
        if it["bid"] in targets and not over_budget():
            d = sba_post("/Pages/CustomerCenter/NoticeDetail.aspx/GetData_notice_detail",
                         {"id": it["bid"], "search_option": "", "search_text": ""},
                         ref_detail, cache_key=f"sba_notice_view_{it['bid']}")
            lst = ((d or {}).get("d") or {}).get("list") or []
            if lst:
                row = lst[0]
                if row.get("title"):
                    it["title"] = strip_tags(html.unescape(row["title"])).strip()
                it["posted"] = smart_date(row.get("write_date")) or it["posted"]
                body = strip_tags(row.get("content") or "")
            time.sleep(0.25)
        rec = _new_rec("sba", "SBA", "공지사항", "서울경제진흥원", it["title"], it["url"],
                       rid=f"sba:notice:{it['bid']}", posted=it["posted"], attachments=atts)
        if add_notice(notices, educations, rec, body):
            added += 1
    return added


# ----------------------------------------------------------------------------
# 7) 테크노파크(TP) — 지역 테크노파크 사업공고·입찰·전문가 모집 게시판
# ----------------------------------------------------------------------------
# 2026-11-29 실측: 아래 5개 TP 는 목록·상세 모두 비로그인 GET(서버렌더 HTML)로
# 받아진다. tp.or.kr 은 '사학연금공단' 사이트라 테크노파크가 아니어서 넣지 않았다
# (한국테크노파크진흥회는 technopark.kr 이며 현재 404 — 확인 필요).
#   · 경기TP  gtp.or.kr(공지사항·전문인력 모집공고) + pms.gtp.or.kr(지원사업 공고)
#   · 서울TP seoultp.or.kr(기업지원공고·입찰공고)
#   · 인천TP  itp.or.kr(지원사업·기관공고)
#   · 충남TP  ctp.or.kr(사업공고·공지사항·입찰공고)
#   · 부산TP  btp.or.kr(사업공고)

def attachment_text(name: str, url: str, key: str, timeout: int = 30) -> str:
    """첨부 PDF/HWPX/TXT 를 받아 본문 텍스트로. HWP(바이너리)는 변환 불가."""
    low = (name or "").lower()
    if not low.endswith((".pdf", ".hwpx", ".txt")):
        return ""
    ext = os.path.splitext(low)[1].lstrip(".")
    data = http_get(url, cache_key=key, ext=ext, binary=True, timeout=timeout)
    if not data:
        return ""
    txt = text_from_attachment(name, data)
    # 표·이미지에서 같은 단어가 수십 번 반복돼 나오는 경우(예: "뿌리기업 뿌리기업 …")
    txt = re.sub(r"(?:^|\s)([^\s]{1,12})(?:\s+\1){4,}", r" \1", txt)
    return txt


# --- 경기테크노파크 -----------------------------------------------------------
GTP_PMS = "https://pms.gtp.or.kr/web/business/webBusinessList.do"
GTP_PMS_VIEW = "https://pms.gtp.or.kr/web/business/webBusinessView.do"
GTP_BBS_LIST = "https://www.gtp.or.kr/web/bbs/noticeList.jsp"
GTP_BBS_VIEW = "https://www.gtp.or.kr/web/bbs/noticeView.jsp"
GTP_BBS = [("anno", "공지사항", 2), ("expert", "전문인력 모집공고", 1)]


def collect_gtp(notices, educations, fast: bool, pms_pages: int = 2,
                detail_limit: int = 8) -> int:
    log("  · 경기테크노파크 지원사업공고·공지·전문인력 모집 …")
    added = 0

    # (1) 지원사업 공고 — 목록 표에 접수기간(시작~마감)이 구조화되어 있다.
    #     상세는 HWP 문서 뷰어가 HTML 로 박혀 있어 목록 정보만 쓴다.
    for pg in range(1, (1 if fast else pms_pages) + 1):
        h = http_get(f"{GTP_PMS}?pageUnit=50&page={pg}", cache_key=f"gtp_pms_{pg}")
        if not h:
            break
        n_rows = 0
        for row in re.split(r"<tr[^>]*>", h):
            bm = re.search(r"fn_goView\('(\d+)'\)", row)
            tm = re.search(r'title="([^"]*)"', row)
            if not bm or not tm:
                continue
            cells = re.findall(r"<td[^>]*>([\s\S]*?)</td>", row)
            if len(cells) < 6:
                continue
            title = html.unescape(tm.group(1)).strip()
            if not title:
                continue
            kind = strip_tags(cells[2]).strip()
            owner = strip_tags(cells[4]).strip()
            period = strip_tags(cells[5]).strip()
            ds = dates_in_text(period)
            rec = _new_rec(
                "gtp", "경기TP", "지원사업공고",
                "경기테크노파크" + (f" · {owner}" if owner else ""),
                title, f"{GTP_PMS_VIEW}?b_idx={bm.group(1)}", rid=f"gtp:pms:{bm.group(1)}",
                start=ds[0] if len(ds) > 1 else None, end=ds[-1] if ds else None,
                category=kind, deadline_text=period,
                detailNote="경기TP 지원사업 목록 정보 · 사업내용·자격요건은 원문 확인")
            if not ds and "마감" in period:
                rec["statusText"] = "마감"
            if add_notice(notices, educations, rec, ""):
                added += 1
            n_rows += 1
        log(f"      지원사업공고 p{pg} {n_rows}건")
        if n_rows < 10:
            break
        time.sleep(0.25)

    # (2) 게시판: 공지사항(사업 공고·모집 안내 포함) / 전문인력 모집공고
    for gubun, label, pages in GTP_BBS:
        items: List[Dict[str, Any]] = []
        for pg in range(1, (1 if fast else pages) + 1):
            h = http_get(f"{GTP_BBS_LIST}?gubun={gubun}" + (f"&cPage={pg}" if pg > 1 else ""),
                         cache_key=f"gtp_bbs_{gubun}_{pg}")
            if not h:
                break
            for row in re.split(r'<tr class="tr">', h)[1:]:
                m = re.search(r'noticeView\.jsp\?gubun=[a-z]+&cPage=\d+&no=(\d+)"[^>]*>\s*<span>([\s\S]*?)</span>', row)
                if not m:
                    continue
                cells = re.findall(r"<td[^>]*>([\s\S]*?)</td>", row)
                dm = re.search(r"<td>\s*<span>(20\d{2}-\d{2}-\d{2})</span>", row)
                items.append({"no": m.group(1), "title": strip_tags(m.group(2)).strip(),
                              "writer": strip_tags(cells[2]).strip() if len(cells) > 2 else "",
                              "posted": dm.group(1) if dm else None})
            time.sleep(0.2)
        log(f"      {label} {len(items)}건")
        limit = 6 if gubun == "expert" else (0 if fast else detail_limit)
        targets = {it["no"] for it in pick_detail_targets(items, limit)} if limit else set()
        for it in items:
            body, atts = "", []
            if it["no"] in targets and not over_budget():
                d = http_get(f"{GTP_BBS_VIEW}?gubun={gubun}&no={it['no']}&cPage=1",
                             cache_key=f"gtp_view_{gubun}_{it['no']}")
                if d:
                    bm = re.search(r'<div class="board_cont_box">([\s\S]*?)</div>\s*</div>', d)
                    if bm:
                        body = strip_tags(bm.group(1))
                    tm = re.search(r'<p class="board_title">([\s\S]*?)</p>', d)
                    if tm:
                        it["title"] = strip_tags(tm.group(1)) or it["title"]
                    atts = [{"name": strip_tags(nm).strip(),
                             "url": urljoin("https://www.gtp.or.kr/", html.unescape(u))}
                            for u, nm in re.findall(
                                r'<a href="(/web/common/download\.jsp\?[^"]+)"[^>]*>([^<]+)</a>', d)][:5]
                    best = ""
                    for a in atts:
                        if a["name"].lower().endswith((".pdf", ".hwpx")):
                            t = attachment_text(a["name"], a["url"],
                                                f"gtpfile_{gubun}_{it['no']}_{_stable_key(a['name'])}")
                            if len(t) > len(best):
                                best = t
                            time.sleep(0.2)
                    if best:
                        body = (body + "\n" + best) if body else best
                time.sleep(0.2)
            rec = _new_rec("gtp", "경기TP", label, "경기테크노파크", it["title"],
                           f"{GTP_BBS_VIEW}?gubun={gubun}&no={it['no']}",
                           rid=f"gtp:{gubun}:{it['no']}", posted=it["posted"],
                           contact=it["writer"], attachments=atts)
            if add_notice(notices, educations, rec, body):
                added += 1
    return added


# --- 서울테크노파크 -----------------------------------------------------------
STP_BASE = "https://www.seoultp.or.kr"
STP_BOARDS = [("nd19746", "기업지원공고"), ("nd26539", "입찰공고")]


def collect_seoultp(notices, educations, fast: bool, pages: int = 2,
                    detail_limit: int = 8) -> int:
    log("  · 서울테크노파크 기업지원공고·입찰공고 …")
    added = 0
    for menu, label in STP_BOARDS:
        items: List[Dict[str, Any]] = []
        for pg in range(1, (1 if fast else pages) + 1):
            h = http_get(f"{STP_BASE}/user/{menu}.do" + (f"?page={pg}" if pg > 1 else ""),
                         cache_key=f"stp_{menu}_{pg}")
            if not h:
                break
            for row in re.split(r"<tr>", h)[1:]:
                m = re.search(r"goBoardView\('/user/nd\d+\.do','View','(\d+)'\);\">([\s\S]*?)</a>", row)
                if not m:
                    continue
                dm = re.search(r"(20\d{2}\.\d{2}\.\d{2})", row)
                title = strip_tags(m.group(2)).strip()
                if not title:
                    continue
                items.append({"no": m.group(1), "title": title,
                              "posted": smart_date(dm.group(1)) if dm else None})
            time.sleep(0.2)
        log(f"      {label} {len(items)}건")
        targets = {it["no"] for it in ([] if fast else pick_detail_targets(items, detail_limit))}
        for it in items:
            body, atts = "", []
            if it["no"] in targets and not over_budget():
                d = http_get(f"{STP_BASE}/user/{menu}.do?View&boardNo={it['no']}",
                             cache_key=f"stp_view_{menu}_{it['no']}")
                if d:
                    body = region_text(d, ['<div class="table-cont">'],
                                       ['<th scope="row">첨부파일', 'class="downfile-list"', '<div class="paging">'])
                    atts = [{"name": strip_tags(nm).strip(),
                             "url": f"{STP_BASE}/common/attachfile/attachfileDownload.do?attachNo={ano}"}
                            for ano, nm in re.findall(
                                r"attachfileDownload\('/common/attachfile/attachfileDownload\.do','(\d+)'\)\">([\s\S]*?)</a>",
                                d)][:6]
                    best = ""
                    for a in atts:
                        if a["name"].lower().endswith(".pdf"):
                            t = attachment_text(a["name"], a["url"],
                                                f"stpfile_{it['no']}_{_stable_key(a['name'])}", timeout=40)
                            if len(t) > len(best):
                                best = t
                            time.sleep(0.2)
                    if best:
                        body = (body + "\n" + best) if body else best
                time.sleep(0.2)
            rec = _new_rec("seoultp", "서울TP", label, "서울테크노파크", it["title"],
                           f"{STP_BASE}/user/{menu}.do", rid=f"seoultp:{menu}:{it['no']}",
                           posted=it["posted"], attachments=atts,
                           detailNote="" if body else "본문이 이미지·첨부로만 게시됨 · 원문 확인")
            rec["url"] = f"{STP_BASE}/user/{menu}.do?View&boardNo={it['no']}"
            if add_notice(notices, educations, rec, body):
                added += 1
    return added


# --- 인천테크노파크 -----------------------------------------------------------
ITP_BASE = "https://www.itp.or.kr"
ITP_BOARDS = [("13", "지원사업"), ("14", "기관공고")]


def collect_itp(notices, educations, fast: bool, detail_limit: int = 8) -> int:
    log("  · 인천테크노파크 지원사업·기관공고 …")
    added = 0
    for tmid, label in ITP_BOARDS:
        h = http_get(f"{ITP_BASE}/intro.asp?tmid={tmid}", cache_key=f"itp_list_{tmid}")
        if not h:
            continue
        items: List[Dict[str, Any]] = []
        for row in re.split(r"<tr>", h)[1:]:
            m = re.search(r"fncShow\('(\d+)'\)\">([\s\S]*?)</a>", row)
            if not m:
                continue
            title = strip_tags(m.group(2)).strip()
            if not title:
                continue
            km = re.search(r'<td class="subjectc">([^<]*)</td>', row)
            dm = re.search(r'class="idWriteDateData">\s*(20\d{2}-\d{2}-\d{2})', row)
            sm = re.search(r"alt='([^']+)'", row)
            items.append({"seq": m.group(1), "title": title,
                          "kind": strip_tags(km.group(1)).strip() if km else "",
                          "posted": dm.group(1) if dm else None,
                          "state": sm.group(1) if sm else ""})
        log(f"      {label} {len(items)}건")
        targets = {it["seq"] for it in ([] if fast else pick_detail_targets(items, detail_limit))}
        if not fast and len(items) <= 12:
            targets = {it["seq"] for it in items}      # 목록이 짧은 기관은 전부 상세 확인
        for it in items:
            body, atts, end, deadline_text = "", [], None, ""
            if it["seq"] in targets and not over_budget():
                d = http_get(f"{ITP_BASE}/intro.asp?tmid={tmid}&seq={it['seq']}",
                             cache_key=f"itp_view_{tmid}_{it['seq']}")
                if d:
                    body = region_text(d, ['<div class="editor">', '<div class="view_area">'],
                                       ['<!--// editor', 'class="file_area"', 'id="reply"'])
                    em = re.search(r"마감일\s*</strong>\s*:\s*(20\d{2}-\d{2}-\d{2})", d) or \
                        re.search(r"<span>마감일</span>\s*</dt>\s*<dd class=\"vdd\">\s*(20\d{2}-\d{2}-\d{2})", d)
                    if em:
                        end = em.group(1)
                        deadline_text = f"마감일 {end}"
                    atts = [{"name": strip_tags(nm).strip(),
                             "url": urljoin(ITP_BASE + "/", html.unescape(u))}
                            for u, nm in re.findall(
                                r'<a href="([^"]*(?:fileDown|download)[^"]*)"[^>]*>([^<]{2,120})</a>', d, re.I)][:5]
                time.sleep(0.2)
            rec = _new_rec("itp", "인천TP", label, "인천테크노파크" + (f" · {it['kind']}" if it["kind"] else ""),
                           it["title"], f"{ITP_BASE}/intro.asp?tmid={tmid}&seq={it['seq']}",
                           rid=f"itp:{tmid}:{it['seq']}", posted=it["posted"], end=end,
                           deadline_text=deadline_text, category=it["kind"], attachments=atts,
                           statusText=it["state"])
            if add_notice(notices, educations, rec, body):
                added += 1
    return added


# --- 충남테크노파크 -----------------------------------------------------------
CTP_BASE = "https://www.ctp.or.kr"
CTP_BOARDS = [("/business/data.do", "사업공고", "datadetail.do", True),
              ("/community/notice.do", "공지사항", "noticedetail.do", False),
              ("/community/bid.do", "입찰공고", "biddetail.do", False)]


def collect_ctp(notices, educations, fast: bool) -> int:
    log("  · 충남테크노파크 사업공고·공지사항·입찰공고 …")
    added = 0
    for path, label, detail, has_end in CTP_BOARDS:
        h = http_get(CTP_BASE + path, cache_key="ctp_" + detail)
        if not h:
            continue
        n = 0
        for row in re.split(r"<tr>", h)[1:]:
            m = re.search(re.escape(detail) + r"\?seq=(\d+)(?:&bc=\d+)?'[^>]*>([^<]+)</a>", row)
            if not m:
                continue
            title = strip_tags(html.unescape(m.group(2))).strip()
            if not title:
                continue
            end = None
            if has_end:
                em = re.search(r"<span class='cod1[^']*'>\s*(20\d{2}-\d{2}-\d{2})", row)
                end = em.group(1) if em else None
            dm = re.search(r"<li>\s*(20\d{2}-\d{2}-\d{2})\s*</li>", row) or \
                re.search(r"(20\d{2}-\d{2}-\d{2})", row)
            st = "마감" if "list-end" in row and not (end and end >= TODAY.isoformat()) else ""
            rec = _new_rec("ctp", "충남TP", label, "충남테크노파크", title,
                           f"{CTP_BASE}/community/{detail}?seq={m.group(1)}",
                           rid=f"ctp:{detail}:{m.group(1)}",
                           posted=dm.group(1) if dm else None, end=end,
                           detailNote="충남TP 목록 정보 · 본문·자격요건은 원문/첨부 확인")
            if st:
                rec["statusText"] = st
            if add_notice(notices, educations, rec, ""):
                added += 1
            n += 1
        log(f"      {label} {n}건")
        time.sleep(0.2)
    return added


# --- 부산테크노파크 -----------------------------------------------------------
BTP_BOARD = "https://www.btp.or.kr/kor/CMS/Board/Board.do"


def collect_btp(notices, educations, fast: bool, pages: int = 2,
                detail_limit: int = 8) -> int:
    log("  · 부산테크노파크 사업공고 …")
    items: List[Dict[str, Any]] = []
    for pg in range(1, (1 if fast else pages) + 1):
        h = http_get(f"{BTP_BOARD}?mCode=MN013&page={pg}", cache_key=f"btp_biz_{pg}")
        if not h:
            break
        found = 0
        for row in re.split(r"<tr", h)[1:]:
            m = re.search(r"mCode=MN013&(?:page=\d+&)?mode=view&mgr_seq=(\d+)&board_seq=(\d+)", row)
            if not m:
                continue
            tm = re.search(r'<span class="titleHover">([\s\S]*?)</span>', row)
            if not tm:
                continue
            pm = re.search(r'<td class="period">([\s\S]*?)</td>', row)
            period = strip_tags(html.unescape(pm.group(1))) if pm else ""
            ds = dates_in_text(period)
            sm = re.search(r'<span class="status st\d">([^<]+)</span>', row)
            dm = re.search(r'<td class="date">([\d\.]+)</td>', row)
            items.append({"mgr": m.group(1), "seq": m.group(2),
                          "title": strip_tags(html.unescape(tm.group(1))).strip(),
                          "period": re.sub(r"\s+", " ", period).strip(),
                          "start": ds[0] if len(ds) > 1 else None,
                          "end": ds[-1] if ds else None,
                          "state": strip_tags(sm.group(1)).strip() if sm else "",
                          "posted": smart_date(dm.group(1)) if dm else None})
            found += 1
        log(f"      사업공고 p{pg} {found}건")
        if found < 10:
            break
        time.sleep(0.2)

    targets = {it["seq"] for it in ([] if fast else pick_detail_targets(items, detail_limit))}
    added = 0
    for it in items:
        body = ""
        if it["seq"] in targets and not over_budget():
            d = http_get(f"{BTP_BOARD}?mCode=MN013&mode=view&mgr_seq={it['mgr']}&board_seq={it['seq']}",
                         cache_key=f"btp_view_{it['seq']}")
            if d:
                parts: List[str] = []
                for lm in re.finditer(r'<li>\s*<span class="tit[^"]*">([^<]*)</span>([\s\S]*?)</li>', d):
                    label = strip_tags(lm.group(1)).strip()
                    val = strip_tags(lm.group(2)).strip()
                    if label and val:
                        parts.append(f"{label}: {val}")
                intro = region_text(d, ['<div class="txt-box">'], ['<div class="biz-date"'])
                if intro:
                    parts.insert(0, intro)
                body = "\n".join(parts)
            time.sleep(0.2)
        rec = _new_rec("btp", "부산TP", "사업공고", "부산테크노파크", it["title"],
                       f"{BTP_BOARD}?mCode=MN013&mode=view&mgr_seq={it['mgr']}&board_seq={it['seq']}",
                       rid=f"btp:{it['seq']}", posted=it["posted"],
                       start=it["start"], end=it["end"], deadline_text=it["period"],
                       statusText=it["state"])
        if add_notice(notices, educations, rec, body):
            added += 1
    return added


# --- 한국테크노파크진흥회 「테크노파크 알림소식 > 사업공고」(전국 TP 링크보드) ---
# 전국 19개 TP 사업공고를 한 게시판에 모아 원문 링크로 연결한다(2026-11-29 실측: 1,172건).
# 아래 개별 5개 TP 는 입찰·전문인력 모집공고까지 보지만, 이 링크보드로 나머지 지역
# (강원·경남·대구·제주·광주·전북·경북·울산·충북·세종·대전·전남·경기대진 등)을 채운다.
# 개별 수집 중인 TP 공고는 링크보드에서 건너뛰어 중복을 만들지 않는다.
KTPA_LINKBOARD = "https://www.technopark.or.kr/www/linkBoard/list.do?mid=1012&type=P"
TP_COVERED_HOSTS = ("gtp.or.kr", "seoultp.or.kr", "itp.or.kr", "ctp.or.kr", "btp.or.kr")


def collect_ktpa(notices, educations, fast: bool, pages: int = 3) -> int:
    log("  · 한국테크노파크진흥회 전국 TP 사업공고 링크보드 …")
    added = 0
    prioritized = 0
    stop_before = (TODAY - timedelta(days=45)).isoformat()
    for pg in range(1, (1 if fast else pages) + 1):
        url = KTPA_LINKBOARD + (f"&pageNo={pg}" if pg > 1 else "")
        h = http_get(url, cache_key=f"ktpa_link_{pg}")
        if not h:
            break
        rows = re.findall(
            r"<tr>\s*<td>(\d+)</td>\s*<td>([^<]*)</td>\s*<td class=\"tal\">[\s\S]*?"
            r"<a href=\"([^\"]+)\"[^>]*>([\s\S]*?)</a>[\s\S]*?<td>(\d{4}-\d{2}-\d{2})</td>",
            h)
        if not rows:
            break
        oldest = "9999-99-99"
        for num, region, href, raw_title, posted in rows:
            title = strip_tags(html.unescape(raw_title)).strip()
            if not title:
                continue
            oldest = min(oldest, posted)
            host = urlparse(href).netloc.replace("www.", "")
            if any(host.endswith(x) for x in TP_COVERED_HOSTS):
                continue        # 개별 수집기가 이미 가져가는 TP
            rec = _new_rec("ktpa", "전국TP(진흥회)", "사업공고",
                           "한국테크노파크진흥회 · " + (region or "지역미상"),
                           title, html.unescape(href), rid=f"ktpa:{num}", posted=posted,
                           detailNote="전국 TP 사업공고 링크보드 · 상세는 원문 확인")
            # 전문가·평가위원·용역 공고는 원문 페이지에서 ‘접수기간’ 표기를 찾아 마감일을 살핀다
            if DETAIL_PRIORITY_RE.search(title) and prioritized < 4 and not over_budget():
                prioritized += 1
                d0 = http_get(rec["url"], cache_key=f"ktpa_view_{num}")
                if d0:
                    resolve_deadline(rec, strip_tags(d0))
                time.sleep(0.2)
            if add_notice(notices, educations, rec, ""):
                added += 1
        log(f"      링크보드 p{pg} {len(rows)}건 (최저 등록일 {oldest})")
        if oldest < stop_before:
            break
        time.sleep(0.25)
    return added


# ----------------------------------------------------------------------------
# 8) 나라장터(G2B) 용역 입찰공고 — 공공데이터포털 조달청 OpenAPI
# ----------------------------------------------------------------------------
# 공공데이터포털 15129394 「조달청 나라장터 입찰공고정보서비스」의 용역 조회
# (`getBidPblancListInfoServc02`)를 쓴다. 인증키는 환경변수 G2B_API_KEY 또는
# 이 폴더의 .g2b_key(git 제외, chmod 600)에서만 읽는다.
#   · 하루 호출 한도(1,000콜)를 아끼려고 7일치를 한 번에 받아 numOfRows=999 로
#     페이지를 넘기며 모으고(보통 6~7콜), 걸러내기는 받은 뒤 로컬에서 한다.
#   · 응답은 data/cache 에 남겨 같은 기간을 다시 조회하지 않는다(--refresh 면 새로 받음).
#   · 청소·경비·시설·폐기물·운송·숙박/여행·감리·설계 같은 단순 용역은 버리고,
#     경영·컨설팅·정책연구·평가·교육훈련·마케팅/판로·AI·DX·데이터·정보화(ISP)·
#     스마트공장 쪽만 남긴다(G2B_KEEP_RE → G2B_DROP_RE 순으로 판정).
G2B_ENDPOINT = ("https://apis.data.go.kr/1230000/ad/BidPublicInfoService02/"
                "getBidPblancListInfoServc02")
G2B_KEY_FILE = os.path.join(BASE_DIR, ".g2b_key")

# 남길 공고 (경영지도사·AX·컨설팅·연구용역·평가·교육·마케팅·경영·전략·스마트공장·
# 디지털전환·AI). 용역 입찰 제목에 실제로 쓰이는 표현만 넣는다.
G2B_KEEP_RE = re.compile(r"""
 (경영지도사|경영\s*컨설팅|경영컨설팅|경영\s*진단|경영\s*전략|경영\s*혁신|경영\s*자문|기업\s*진단|기업진단)
|(컨설팅|컨설턴트|정책\s*자문|자문\s*용역|자문사업|전문가\s*자문|자문단)
|(전략\s*(?:수립|기획|개발|연구|자문|보고서|고도화)|비전\s*수립|마스터\s*플랜|중장기\s*(?:계획|전략|발전)|정책\s*(?:연구|기획|제안)|정책연구)
|(연구용역|학술\s*연구|인식\s*조사|만족도\s*조사|시장\s*조사|여론\s*조사|성과\s*분석|지표\s*개발|평가\s*(?:모형|체계|지표|도구)|개인정보\s*영향평가|연구\s*(?:개발|과제|보고서)|(?:기업|산업|시장|경영|인력|고용|정보화|데이터)\s*(?:실태조사|통계))
|(사업화|창업\s*(?:지원|교육|컨설팅|보육)|보육\s*지원|투자\s*유치|비즈니스\s*모델|기술\s*사업화)
|(마케팅|브랜드\s*(?:개발|전략|경영)|판로|수출\s*(?:지원|컨설팅|전략|마케팅)|바이어|글로벌\s*진출\s*지원)
|(esg|지속가능\s*경영|공급망\s*실사)
|(교육\s*(?:과정|프로그램|콘텐츠|운영|위탁|개발|훈련|서비스)|직무\s*교육|역량\s*강화|양성\s*과정|아카데미|연수\s*프로그램|훈련\s*프로그램|이러닝|e-?러닝|원격\s*교육|교육훈련|강사\s*(?:양성|파견|교육))
|(\bai\b|인공지능|생성형|챗봇|\bllm\b|초거대|지능정보)
|(디지털\s*전환|디지털전환|\bdx\b|\bax\b|스마트\s*(?:공장|제조|생태공장)|제조\s*혁신|스마트화)
|(데이터\s*(?:플랫폼|분석|구축|품질|거버넌스|활용|표준|기반)|빅데이터|클라우드|정보화\s*(?:전략|계획|사업)|isp|ismp|디지털\s*트윈|메타버스|확장현실|\bxr\b|사물인터넷|\biot\b|\brpa\b|자동화\s*(?:구축|시스템|도입)|로봇\s*(?:도입|구축|활용|개발))
|(인적자원|인사\s*(?:제도|관리|혁신)|노무\s*(?:자문|컨설팅)|조직\s*(?:진단|문화|혁신)|직무\s*분석|성과관리\s*체계)
|(역량\s*진단|역량\s*개발|역량\s*향상|역량\s*제고)
""", re.X | re.I)

# 버릴 공고 — 단순 시설·청소·경비·운송·감리·설계, 그리고 내 분야와 겹치지 않는
# 농림수산·의료·환경·문화·디자인·어학·지역개발(마을만들기) 분야.
G2B_DROP_RE = re.compile(r"""
 (청소|경비|시설관리|시설\s*관리|환경미화|소독|방역|조경|폐기물|재활용|철거|석면|해체|건설폐기물)
|(급식|식당|구내식당|버스|차량|임차|렌트|통학|숙박|항공|여행|체험학습|수학여행|방과후|돌봄|보험|승강기|소방|전기안전)
|(상수도|하수|정밀안전점검|측량|설계|감리|감독|건설사업관리|\bcm\b|정비사업|보수공사|도장|방수|시험|검사|의료|건강진단|번역|통역)
|(유지보수|유지관리|유지\s*관리|운영\s*대행|경비용역|단가계약|연간\s*단가)
|(입찰\s*집행계획|사업수행능력평가서|감독\s*권한)
|(지역역량강화|마을만들기|마을\s*만들기|기초생활거점|도시재생|취약지역|휴먼케어|새뜰마을|농촌|농업|축산|수산|어촌|임업|산림|유해발굴|발굴조사|문화재|낙농|팜유)
|(외국어|어학|토익|토플|영어|중국어|일본어|회화|유학생|원어민|어학연수)
|(감염병|마이크로바이옴|오가노이드|바이러스|백신|항체|임상|보건|병원|치료|질환|환자|의약|제약|의료제품)
|(오염|환경\s*(?:관리|영향|기초)|대기|수질|토양|소음|진동|탄소|에너지\s*(?:자립|효율)|수소|발전소|전력)
|(전시|박람회|축제|공연|행사\s*운영|개막식|체육|스포츠|관광|도서관|박물관|미술관|문화\s*예술|부스|성과공유회|교류회)
|(인쇄|영상|방송|사보|소식지|캐릭터|디자인|광고|홍보물|굿즈)
|(해외\s*연수|국외\s*연수|글로벌\s*연수|현장교육|런케이션|해외\s*교육|글로벌\s*교육\s*프로그램|창업\s*연수)
|(교통영향|재해영향|환경영향|성별영향|아파트|재정비|공동주택|지구단위|도로|지방도|공사\b|터널|취수탑|하천|댐|항만)
|(앵커|글로컬|특성화|캠프|멘토링\s*프로그램|현장\s*실습)
|(안전보건|안전관리|위험성평가|소방시설|범죄예방|금연)
""", re.X | re.I)


def g2b_api_key() -> Optional[str]:
    """나라장터 API 키 — 환경변수 우선, 없으면 .g2b_key 파일(600)."""
    key = (os.environ.get("G2B_API_KEY") or "").strip()
    if not key and os.path.exists(G2B_KEY_FILE):
        try:
            with open(G2B_KEY_FILE, encoding="utf-8") as f:
                key = f.read().strip()
        except OSError as e:
            log(f"    ! .g2b_key 읽기 실패 {e}")
    return key or None


def g2b_get(params: Dict[str, Any], cache_key: str) -> Optional[Dict[str, Any]]:
    """나라장터 API 호출 + 응답 JSON 캐시. 키는 요청에만 쓰고 파일에 남기지 않는다."""
    p = cache_path(cache_key, "json")
    if os.path.exists(p) and not REFRESH:
        try:
            return json.load(open(p, encoding="utf-8"))
        except Exception:
            pass
    try:
        r = SESSION.get(G2B_ENDPOINT, params=params, timeout=90)
    except Exception as e:
        log(f"    ! 나라장터 API 요청 실패 :: {e}")
        return None
    if r.status_code != 200:
        log(f"    ! 나라장터 API HTTP {r.status_code} :: {r.text[:200]}")
        return None
    try:
        data = r.json()
    except Exception:
        log("    ! 나라장터 API 응답이 JSON 이 아님(인증키·호출한도 확인)")
        return None
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    return data


def _num(v: Any) -> Optional[int]:
    try:
        s = str(v if v is not None else "").replace(",", "").strip()
        return int(float(s)) if s else None
    except ValueError:
        return None


def g2b_record(it: Dict[str, Any], title: str) -> Dict[str, Any]:
    """API 한 건 → 레이더 공고 레코드.

    bidClseDt→applyEnd, bidNtceDt→postedAt, bidNtceDtlUrl→url,
    ntceInsttNm/dminsttNm→org 로 매핑하고 성격은 '수행기관·법인참여'로 둔다.
    """
    no = str(it.get("bidNtceNo") or "").strip()
    ord_ = str(it.get("bidNtceOrd") or "000").strip() or "000"
    inst = (it.get("ntceInsttNm") or "").strip()
    dmin = (it.get("dminsttNm") or "").strip()
    close = str(it.get("bidClseDt") or "").strip()
    begin = str(it.get("bidBeginDt") or "").strip()
    qual = str(it.get("bidQlfctRgstDt") or "").strip()
    openg = str(it.get("opengDt") or "").strip()
    lrg = (it.get("pubPrcrmntLrgClsfcNm") or "").strip()
    mid = (it.get("pubPrcrmntMidClsfcNm") or "").strip()

    deadline_text = ""
    if close:
        deadline_text = f"입찰마감 {close}"
    elif qual:
        deadline_text = f"입찰참가자격등록마감 {qual}"
    elif openg:
        deadline_text = f"개찰 {openg} · 입찰마감일 미공개"

    parts: List[str] = []
    if lrg or mid:
        parts.append("분류 " + "/".join(x for x in (lrg, mid) if x))
    amt = _num(it.get("asignBdgtAmt")) or _num(it.get("presmptPrce"))
    if amt:
        parts.append(f"{'배정예산' if _num(it.get('asignBdgtAmt')) else '추정가격'} {amt:,}원")
    if it.get("cntrctCnclsMthdNm"):
        parts.append(f"계약방법 {it['cntrctCnclsMthdNm']}")
    if it.get("sucsfbidMthdNm"):
        parts.append(f"낙찰방법 {it['sucsfbidMthdNm']}")
    if dmin and dmin != inst:
        parts.append(f"수요기관 {dmin}")
    if it.get("ntceInsttOfclNm"):
        parts.append("담당 " + str(it["ntceInsttOfclNm"]).strip()
                     + (f" {it['ntceInsttOfclTelNo']}" if it.get("ntceInsttOfclTelNo") else ""))

    atts: List[Dict[str, str]] = []
    for i in range(1, 11):
        u = (it.get(f"ntceSpecDocUrl{i}") or "").strip()
        nm = (it.get(f"ntceSpecFileNm{i}") or "").strip()
        if u:
            atts.append({"name": nm or f"입찰공고 첨부{i}", "url": u})

    rec: Dict[str, Any] = {
        "id": f"g2b:{no}:{ord_}",
        "source": "g2b",
        "sourceLabel": "나라장터(G2B)",
        "board": "용역입찰",
        "org": inst or dmin or "조달청 나라장터",
        "title": title,
        "url": (it.get("bidNtceDtlUrl") or it.get("bidNtceUrl") or "").strip(),
        "postedAt": None,          # 아래에서 bidNtceDt 로 채운다
        "applyStart": smart_date(begin) if begin else None,
        "applyEnd": smart_date(close) if close else None,
        "deadlineText": deadline_text,
        "summary": " · ".join(parts),
        "eligibility": "",
        "documents": [],
        "applyMethod": "나라장터 전자입찰" + (f" ({it['bidMethdNm']})" if it.get("bidMethdNm") else ""),
        "contact": " ".join(x for x in [str(it.get("ntceInsttOfclNm") or "").strip(),
                                        str(it.get("ntceInsttOfclTelNo") or "").strip()] if x),
        "attachments": atts,
        "category": mid or lrg,
        "noticeNo": (it.get("refNo") or "").strip(),
        "budget": amt,
        "bidType": (it.get("srvceDivNm") or "용역").strip(),
        "hasDetail": False,
        "detailNote": "나라장터 입찰공고 API 요약 · 과업지시서·규격서는 첨부파일과 원문에서 확인",
        "prerequisiteText": "",
        "prerequisiteEdu": False,
    }
    rec["postedAt"] = smart_date(str(it.get("bidNtceDt") or "")) or rec["postedAt"]
    return rec


def collect_g2b(notices: List[Dict[str, Any]], educations: List[Dict[str, Any]],
                fast: bool, days: int = 7, max_pages: int = 8) -> int:
    log(f"  · 나라장터(G2B) 용역 입찰공고 API (최근 {days}일) …")
    key = g2b_api_key()
    if not key:
        log("    ! G2B_API_KEY(또는 .g2b_key) 없음 — 나라장터 수집 생략")
        return 0
    bgn = (TODAY - timedelta(days=max(1, days) - 1)).strftime("%Y%m%d") + "0000"
    end = TODAY.strftime("%Y%m%d") + "2359"

    rows: List[Dict[str, Any]] = []
    total: Optional[int] = None
    seen_no: set = set()
    for pg in range(1, (1 if fast else max_pages) + 1):
        data = g2b_get({"serviceKey": key, "pageNo": pg, "numOfRows": 999,
                        "inqryDiv": 1, "inqryBgnDt": bgn, "inqryEndDt": end,
                        "type": "json"}, f"g2b_servc_{bgn}_{end}_{pg}")
        if not data:
            break
        head = ((data.get("response") or {}).get("header") or {})
        if str(head.get("resultCode")) not in ("00", "0"):
            log(f"    ! 나라장터 API 오류 {head.get('resultCode')} {head.get('resultMsg')}")
            break
        body = ((data.get("response") or {}).get("body") or {})
        if total is None:
            total = _num(body.get("totalCount")) or 0
        items = body.get("items") or {}
        if isinstance(items, dict):
            items = items.get("item") or []
        if isinstance(items, dict):
            items = [items]
        if not items:
            break
        page_new = 0
        for it in items:
            k = (str(it.get("bidNtceNo") or ""), str(it.get("bidNtceOrd") or ""))
            if k in seen_no:
                continue
            seen_no.add(k)
            rows.append(it)
            page_new += 1
        log(f"      API p{pg} {page_new}건 (누적 {len(rows)}/{total})")
        if total and len(rows) >= total:
            break
        time.sleep(0.2)
    if not rows:
        log("    ! 나라장터 응답 없음 — 이번 실행은 건너뜀")
        return 0

    kept = 0
    for it in rows:
        title = html.unescape(str(it.get("bidNtceNm") or "")).strip()
        title = re.sub(r"\s+", " ", title)
        if not title:
            continue
        if not G2B_KEEP_RE.search(title) or G2B_DROP_RE.search(title):
            continue
        rec = g2b_record(it, title)
        if not rec.get("url"):
            continue
        resolve_deadline(rec, "")
        classify(rec)
        # 입찰은 사업자·법인 자격으로만 참여할 수 있다 → '수행기관·법인참여'로 고정
        nature = [NATURE_CORP] + [x for x in (rec.get("nature") or []) if x != NATURE_CORP]
        rec["nature"] = list(dict.fromkeys(nature))
        rec["primaryNature"] = NATURE_CORP
        rec["employment"] = list(dict.fromkeys(["사업자·법인 참여"] + (rec.get("employment") or [])))
        rec["employmentRisk"] = True
        rec["fit"] = "법인·기관 참여 검토"
        rec["bid"] = True
        if any(n["id"] == rec["id"] for n in notices):
            continue
        notices.append(rec)
        kept += 1
    log(f"      용역 {len(rows)}건 중 관련 {kept}건 선별")
    return kept


# ----------------------------------------------------------------------------
# 마무리: D-day, 정렬, 통계, 출력
# ----------------------------------------------------------------------------
STALE_CUTOFF = "2026-07-01"          # 2026년 상반기 이전 공고
OLD_CUTOFF = "2026-01-01"            # 2025년 이전(2024·2025년) 이미 끝난 공고는 출력에서 제외
ONGOING_RE = re.compile(r"(상시|수시|연중|예산\s*소진|예산소진|차수별|선착순|모집\s*완료)")


def is_stale_notice(n: Dict[str, Any]) -> bool:
    """제목에 [마감] 표시가 있거나, 마감일 미파싱 + 오래된 공고 → 마감 처리.

    KISA '각 분야별 제안서 평가위원 모집'(상시) 같은 실제 상시 모집은
    deadlineText 에 '상시'가 있어 예외로 남긴다.
    """
    title = n.get("title") or ""
    if re.search(r"[\[\(（]\s*(?:접수\s*)?마감\s*[\]\)）]", title):
        return True
    if ONGOING_RE.search(n.get("deadlineText") or "") or ONGOING_RE.search(title):
        return False
    if not n.get("applyEnd"):
        posted = n.get("postedAt")
        cutoff = max(STALE_CUTOFF, (TODAY - timedelta(days=60)).isoformat())
        if posted and posted < cutoff:
            return True
    return False


def finalize(notices: List[Dict[str, Any]], educations: List[Dict[str, Any]]) -> Dict[str, Any]:
    # 교육 마감 여부 표시
    for e in educations:
        pe = e.get("periodEnd")
        e["closed"] = bool(re.search(r"^\s*\[(마감|접수마감|종료)\]", e["title"])) or bool(
            pe and dday(pe) is not None and dday(pe) < 0)

    # 교육 중복 제거
    seen = set()
    edu_out = []
    for e in educations:
        if e["id"] in seen:
            continue
        seen.add(e["id"])
        edu_out.append(e)

    # 교육 → 공고 매칭
    for n in notices:
        match_educations(n, edu_out)

    # 같은 제목 정규화 (같은 출처·교차 출처 중복 판정에 같이 쓴다)
    def _norm_title(t: str) -> str:
        return re.sub(r"[\s\[\]\(\)（）「」'\"·,.:\-~]", "", t or "")

    # 나라장터(G2B) 입찰공고와 기관 게시판(NIA·TIPA·TP 등)의 같은 건을 하나로 합친다.
    # 본문·첨부가 있는 기관 게시판 쪽을 남기고, 비어 있던 마감일·공고번호를 나라장터에서
    # 채워 넣는다(그래야 마감일이 확인된 공고로 목록에 뜼다).
    by_title: Dict[str, List[Dict[str, Any]]] = {}
    for x in notices:
        by_title.setdefault(_norm_title(x.get("title") or ""), []).append(x)
    merged_g2b: set = set()
    n_merged = 0
    for group in by_title.values():
        if len(group) < 2:
            continue
        g2b_rows = [x for x in group if x.get("source") == "g2b"]
        others = [x for x in group if x.get("source") != "g2b"]
        if not g2b_rows or not others:
            continue
        base = max(others, key=lambda y: (1 if y.get("applyEnd") else 0,
                                          1 if y.get("hasDetail") else 0))
        for src in g2b_rows:
            for f in ("applyEnd", "applyStart", "deadlineText", "noticeNo"):
                if not base.get(f) and src.get(f):
                    base[f] = src[f]
            base["alsoG2B"] = True
            merged_g2b.add(src["id"])
        n_merged += 1
    if merged_g2b:
        notices = [x for x in notices if x["id"] not in merged_g2b]
        log(f"  · 나라장터·기관게시판 중복 공고 {len(merged_g2b)}건 통합({n_merged}개 제목)")

    for n in notices:
        d = dday(n.get("applyEnd"))
        n["dday"] = d
        n["closed"] = bool(d is not None and d < 0) or is_stale_notice(n)
        # 기관 게시판이 알려주는 진행상태(마감/종료)도 마감으로 본다.
        st = str(n.get("statusText") or "")
        if st and re.search(r"(마감|종료|마감됨)", st) and "진행" not in st:
            n["closed"] = True
        if n["closed"]:
            n["ddayLabel"] = "마감"
        elif d is None:
            ongoing = bool(ONGOING_RE.search(n.get("deadlineText") or "")) or \
                bool(ONGOING_RE.search(n.get("title") or ""))
            n["ddayLabel"] = "상시" if ongoing else "날짜미상"
        elif d == 0:
            n["ddayLabel"] = "D-DAY"
        else:
            n["ddayLabel"] = f"D-{d}"
        # 요약이 비어 있으면 제목으로 대체하지 않고 명시
        if not n.get("summary"):
            n["summary"] = ""
            n["summaryNote"] = "본문 미수집 · 원문에서 확인"
        n.setdefault("educationIds", [])
        n["fieldsStatus"] = {
            "overview": len(n.get("summary") or "") >= 30,
            "eligibility": bool(n.get("eligibility")),
            "documents": bool(n.get("documents")),
            "deadline": bool(n.get("applyEnd") or n.get("deadlineText")),
        }

    # 이미 끝난 2024~2025년(그 이전) 공고는 '마감 포함'을 켜도 섞이지 않게 제거
    def _old_ref(x: Dict[str, Any]) -> str:
        return str(x.get("applyEnd") or x.get("postedAt") or "")

    before = len(notices)

    def _is_old_closed(x: Dict[str, Any]) -> bool:
        if not x.get("closed"):
            return False
        ref = _old_ref(x)
        if ref:
            return ref < OLD_CUTOFF
        # 날짜가 아예 없고 제목이 '2025년 …' 처럼 지난 연도 사업인 경우도 제외
        tm = re.match(r"\s*[\[（(]?\s*(20\d{2})", str(x.get("title") or ""))
        return bool(tm and tm.group(1) < OLD_CUTOFF[:4])

    notices = [x for x in notices if not _is_old_closed(x)]
    dropped_old = before - len(notices)
    log(f"  · 2025년 이전 마감 공고 {dropped_old}건 제외")

    # 모집·공고가 아닌 운영 안내(점검·사칭 주의·개최 안내·협약 등)는 마감일을 알 수
    # 없는 채로 '상시·날짜미상'만 채우므로 빼고, 건수는 로그에 남긴다.
    NOT_NOTICE_RE = re.compile(
        r"(점검(\s*(안내|사전))|사칭|시스템\s*작업|서비스\s*(중단|일시)|업무협약|\bMoU\b|"
        r"개최\s*안내|개최안내|보도자료|등산대회|골프대회|공개검증|신년사|송년)|"
        r"(창립\s*\d+\s*주년)|"
        r"((?:선정|평가|심사)\s*결과|수의계약\s*공개|입찰\s*결과|공모전\s*(?:결과|수상))|"
        r"((?:지역|동향)\s*브리프|뉴스레터|보안\s*대응\s*수칙)")

    before2 = len(notices)
    notices = [x for x in notices
               if not ((not x.get("closed")) and not x.get("applyEnd")
                       and NOT_NOTICE_RE.search(str(x.get("title") or "")))]
    log(f"  · 모집·공고가 아닌 운영·행사 안내 {before2 - len(notices)}건 제외")

    # 선정·평가 결과, 낙찰·합격자 발표는 모집 공고가 아니므로 날짜가 있어도 뺀다.
    RESULT_RE = re.compile(
        r"((?:선정|평가|심사)\s*(?:결과|평가\s*결과)|결과\s*(?:안내|공고|발표)|합격자\s*(?:발표|안내)|"
        r"입찰\s*결과|낙찰\s*(?:자|결과)?\s*(?:공고|발표)|개찰\s*결과)")
    before3 = len(notices)
    notices = [x for x in notices
               if not (RESULT_RE.search(str(x.get("title") or ""))
                       and not re.search(r"(모집|공모|공고\s*중|신청\s*접수)", str(x.get("title") or "")))]
    if before3 != len(notices):
        log(f"  · 선정·평가 결과 안내 {before3 - len(notices)}건 제외")

    # 같은 출처에 같은 제목으로 두 번 올라온 건(사업신청 표 + 공지사항 등)은
    # 마감일·본문이 있는 쪽 하나만 남긴다.
    best: Dict[Tuple[str, str], Dict[str, Any]] = {}
    def _score(y: Dict[str, Any]) -> Tuple[int, int]:
        return (1 if y.get("applyEnd") else 0, 1 if y.get("hasDetail") else 0)
    for x in notices:
        k = (str(x.get("source")), _norm_title(x.get("title")))
        prev = best.get(k)
        if prev is None or _score(x) > _score(prev):
            best[k] = x
    if len(best) != len(notices):
        log(f"  · 같은 출처 중복 공고 {len(notices) - len(best)}건 정리")
    notices = list(best.values())

    # 목록 정렬에서 마감일이 확인된(applyEnd 있는) 공고를 앞세우기 위한 표시
    for x in notices:
        x["dated"] = bool(x.get("closed") or x.get("applyEnd"))

    # 정렬: 마감 임박 → 최신
    def sort_key(n: Dict[str, Any]):
        d = n.get("dday")
        return (0 if (d is not None and d >= 0) else 1,
                d if (d is not None and d >= 0) else 9999,
                n.get("postedAt") or "")

    notices.sort(key=sort_key)

    edu_by_id = {e["id"]: e for e in edu_out}
    for n in notices:
        n["educations"] = [edu_by_id[i] for i in n.get("educationIds", []) if i in edu_by_id]

    stats = {
        "total": len(notices),
        "bySource": {},
        "ax": sum(1 for n in notices if n.get("axTags")),
        "d7": sum(1 for n in notices if n.get("dday") is not None and 0 <= n["dday"] <= 7),
        "openDated": sum(1 for n in notices if not n.get("closed") and n.get("applyEnd")),
        "undated": sum(1 for n in notices if not n.get("closed") and not n.get("applyEnd")),
        "expert": sum(1 for n in notices if NATURE_EXPERT in n.get("nature", [])),
        "expertOpenDated": sum(1 for n in notices if NATURE_EXPERT in n.get("nature", [])
                               and not n.get("closed") and n.get("applyEnd")),
        "corpOpenDated": sum(1 for n in notices if NATURE_CORP in n.get("nature", [])
                             and not n.get("closed") and n.get("applyEnd")),
        "expertSafe": sum(1 for n in notices if NATURE_EXPERT in n.get("nature", [])
                          and not n.get("employmentRisk")),
        "expertQualified": sum(1 for n in notices if n.get("expertQualified")),
        "corp": sum(1 for n in notices if NATURE_CORP in n.get("nature", [])),
        "corpOpen": sum(1 for n in notices if NATURE_CORP in n.get("nature", [])
                        and not n.get("closed")),
        "closed": sum(1 for n in notices if n.get("closed")),
        "employmentRisk": sum(1 for n in notices if n.get("employmentRisk")),
        "withEducation": sum(1 for n in notices if n.get("educationIds")),
        "withEligibility": sum(1 for n in notices if n.get("eligibility")),
        "withDocuments": sum(1 for n in notices if n.get("documents")),
        "educations": len(edu_out),
    }
    for n in notices:
        stats["bySource"][n["sourceLabel"]] = stats["bySource"].get(n["sourceLabel"], 0) + 1

    meta = {
        "collectedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "today": TODAY.isoformat(),
        "stats": stats,
        "sources": [
            {"name": "한국경영기술지도사회", "url": "https://www.kmtca.or.kr/?p=23",
             "note": "컨설팅 공지·교육공지·법정교육공지·협회공지 게시판"},
            {"name": "K-Startup", "url": "https://www.k-startup.go.kr/web/contents/rss/bizpbanc-ongoing.do",
             "note": "공개 RSS + 상세 HTML"},
            {"name": "소상공인24", "url": "https://www.sbiz24.kr/",
             "note": "비로그인 JSON API(/api/pbanc/sbiz24PbancList)"},
            {"name": "기업마당", "url": "https://www.bizinfo.go.kr/sii/siia/selectSIIA200View.do",
             "note": "전체 목록 엑셀 + 상세 HTML + 첨부(HWPX/PDF) 본문"},
            {"name": "NIPA 정보통신산업진흥원", "url": "https://www.nipa.kr/home/2-2",
             "note": "사업공고·입찰·공지 게시판(신청기간·D-day 필드)"},
            {"name": "NIA 한국지능정보사회진흥원", "url": "https://www.nia.or.kr/site/nia_kor/ex/bbs/List.do?cbIdx=99835",
             "note": "공지·입찰 게시판, 상세 본문에서 신청기간 추출"},
            {"name": "KISA 한국인터넷진흥원", "url": "https://www.kisa.or.kr/401",
             "note": "공지·입찰 게시판(상단 고정 '제안서 평가위원 모집' 상시 공지 포함)"},
            {"name": "KDATA 한국데이터산업진흥원", "url": "https://www.kdata.or.kr/kr/board/notice_01/boardList.do",
             "note": "공지·새소식 게시판(입찰·사전규격 위주)"},
            {"name": "TIPA 중소기업기술정보진흥원", "url": "https://www.tipa.or.kr/s040101",
             "note": "공지·입찰구매정보, 입찰 마감일은 첨부 공고서 PDF에서 추출"},
            {"name": "비즈니스지원단(bizlink)", "url": "https://www.smes.go.kr/bizlink/board/noticeList.do",
             "note": "공지사항 + '상담위원·전문가·컨설팅' 제목 검색"},
            {"name": "KIBO 기술보증기금", "url": "https://www.kibo.or.kr/main/board/boardType01.do",
             "note": "공지사항 게시판(고문변호사·심사단 등 개인 모집)"},
            {"name": "KODMA 한국중소벤처기업유통원", "url": "https://www.kodma.or.kr/bbs/list.do?key=2409240028",
             "note": "공지·입찰 게시판"},
            {"name": "대·중소기업·농어업협력재단", "url": "https://www.win-win.or.kr/kr/board/notice_enter/boardList.do",
             "note": "사업공고(접수중·상시모집·기간 필드)"},
            {"name": "연구개발특구진흥재단(INNOPOLIS)", "url": "https://www.innopolis.or.kr/newBusiness?menuId=MENU01028",
             "note": "사업공고(진행중·마감·기간 필드, 수행기관 모집 포함)"},
            {"name": "서울경제진흥원(SBA)", "url": "https://www.sba.seoul.kr/Pages/BusinessApply/OngoingList.aspx",
             "note": "사업신청(접수중·전체사업 접수일정 표) + 공지사항 목록·본문 JSON API. "
                     "입찰공고 게시판은 2022년 이후 운영 중단(계약정보시스템·나라장터로 이전)"},
            {"name": "경기테크노파크", "url": "https://www.gtp.or.kr/web/bbs/noticeList.jsp?gubun=expert",
             "note": "공지사항·전문인력 모집공고 게시판 + 지원사업 공고(pms.gtp.or.kr, 접수기간 필드)"},
            {"name": "서울테크노파크", "url": "https://www.seoultp.or.kr/user/nd19746.do",
             "note": "기업지원공고·입찰공고 게시판(상세 본문·PDF 첨부에서 자격요건 추출)"},
            {"name": "인천테크노파크", "url": "https://www.itp.or.kr/intro.asp?tmid=14",
             "note": "지원사업·기관공고 게시판(입찰·평가위원 모집, 마감일 필드)"},
            {"name": "충남테크노파크", "url": "https://www.ctp.or.kr/business/data.do",
             "note": "사업공고(마감일 필드)·공지사항·입찰공고 게시판"},
            {"name": "부산테크노파크", "url": "https://www.btp.or.kr/kor/CMS/Board/Board.do?mCode=MN013",
             "note": "사업공고(접수기간·진행상태 필드, 상세 본문 파싱)"},
            {"name": "전국TP(한국테크노파크진흥회)", "url": "https://www.technopark.or.kr/www/linkBoard/list.do?mid=1012&type=P",
             "note": "전국 19개 테크노파크 사업공고를 모은 링크보드(1,172건) — 원문 TP 사이트로 연결. "
                     "개별 수집 중인 경기·서울·인천·충남·부산TP는 중복 제외"},
            {"name": "나라장터(G2B) 용역 입찰공고", "url": "https://www.g2b.go.kr/",
             "note": "공공데이터포털 조달청 나라장터 입찰공고정보서비스(15129394) "
                     "getBidPblancListInfoServc02 — 최근 7일 용역 입찰 중 경영·컨설팅·정책연구·평가·"
                     "교육·마케팅·AI·DX·데이터·정보화(ISP)·스마트공장 쪽만 제목·분류로 선별"},
        ],
        "license": "공공저작물 출처표시(기업마당·K-Startup·소상공인24). 각 공고 원문 링크를 함께 표시합니다. "
                   "요약·태그는 자동 분류이며 최종 판단은 원문 확인이 필요합니다.",
    }
    return {"meta": meta, "notices": notices, "educations": edu_out}


def _prune(obj):
    """빈 값 제거 + 긴 보조 필드 축약 (data.js 용량 절감)."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in ("prerequisiteText",):
                continue
            v2 = _prune(v)
            if v2 in (None, "", [], {}):
                continue
            out[k] = v2
        return out
    if isinstance(obj, list):
        return [_prune(x) for x in obj if _prune(x) not in (None, "", [], {})]
    if isinstance(obj, str):
        return obj.strip()
    return obj


def write_outputs(data: Dict[str, Any]) -> None:
    data["notices"] = [_prune(n) for n in data["notices"]]
    data["educations"] = [_prune(e) for e in data["educations"]]
    with open(os.path.join(DATA_DIR, "notices.json"), "w", encoding="utf-8") as f:
        json.dump(data["notices"], f, ensure_ascii=False, indent=1)
    with open(os.path.join(DATA_DIR, "educations.json"), "w", encoding="utf-8") as f:
        json.dump(data["educations"], f, ensure_ascii=False, indent=1)
    with open(os.path.join(DATA_DIR, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(data["meta"], f, ensure_ascii=False, indent=2)
    # 파일:// 로 열어도 동작하도록 data.js 내장 (인증 모드에서는 --no-data-js 로 끌 수 있다)
    if WRITE_DATA_JS:
        payload = json.dumps({"meta": data["meta"], "notices": data["notices"],
                              "educations": data["educations"]}, ensure_ascii=False)
        with open(os.path.join(BASE_DIR, "data.js"), "w", encoding="utf-8") as f:
            f.write("window.RADAR_DATA=" + payload + ";")
        size = os.path.getsize(os.path.join(BASE_DIR, "data.js"))
        log(f"  · data.js {size/1024/1024:.2f} MB")


def upload_payload(data: Dict[str, Any], url: str, secret: str) -> bool:
    """수집 결과를 Cloudflare Worker(KV)로 업로드한다.  POST /api/admin/notices

    Worker 가 X-Upload-Secret 헤더를 확인하고 KV의 radar_payload 를 갱신한다.
    """
    body = {
        "meta": data["meta"],
        "notices": data["notices"],
        "courses": data["educations"],
    }
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    log(f"  · 업로드 {url} ({len(payload) / 1024 / 1024:.2f} MB)")
    try:
        res = requests.post(
            url,
            data=payload,
            headers={"Content-Type": "application/json", "X-Upload-Secret": secret},
            timeout=300,
        )
    except Exception as e:  # 네트워크 오류는 수집 결과를 망치지 않는다
        log(f"! 업로드 실패: {e}")
        return False
    if res.status_code >= 300:
        log(f"! 업로드 실패: HTTP {res.status_code} {res.text[:300]}")
        return False
    try:
        info = res.json()
    except Exception:
        info = {}
    log(f"  ✓ 업로드 완료: 공고 {info.get('notices', '?')}건 · 교육 {info.get('courses', '?')}건")
    return True


def main() -> None:
    global REFRESH, VERBOSE, WRITE_DATA_JS
    ap = argparse.ArgumentParser(description="경영지도사·AX 공고 레이더 수집기")
    ap.add_argument("--fast", action="store_true", help="목록만 수집 (상세·첨부 생략)")
    ap.add_argument("--refresh", action="store_true", help="캐시 무시")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--sbiz-detail", type=int, default=120, help="소상공인24 상세 수집 건수")
    ap.add_argument("--biz-detail", type=int, default=90, help="기업마당 상세 수집 건수")
    ap.add_argument("--ks-detail", type=int, default=400, help="K-Startup 상세 수집 건수")
    ap.add_argument("--kmtca-pages", type=int, default=5, help="지도사회 게시판 최대 페이지")
    ap.add_argument("--sanha-pages", type=int, default=2, help="산하기관 게시판 페이지 수")
    ap.add_argument("--sanha-detail", type=int, default=14, help="산하기관 상세 수집 건수(기관당)")
    ap.add_argument("--sba-detail", type=int, default=30, help="서울경제진흥원 공지 상세 수집 건수")
    ap.add_argument("--tp-pages", type=int, default=2, help="테크노파크 게시판 페이지 수")
    ap.add_argument("--tp-detail", type=int, default=8, help="테크노파크 게시판별 상세 수집 건수")
    ap.add_argument("--no-sanha", action="store_true", help="산하기관 수집 생략")
    ap.add_argument("--no-tp", action="store_true", help="테크노파크(경기·서울·인천·충남·부산TP) 수집 생략")
    ap.add_argument("--no-g2b", action="store_true", help="나라장터(G2B) 용역 입찰 수집 생략")
    ap.add_argument("--g2b-days", type=int, default=7, help="나라장터 조회 기간(일, 기본 7)")
    ap.add_argument("--g2b-max-pages", type=int, default=8,
                    help="나라장터 API 최대 페이지(999건/페이지 · 호출한도 절약용)")
    ap.add_argument("--tp-only", action="store_true", help="테크노파크만 수집 (로컬 점검용)")
    ap.add_argument("--upload-url", default=os.environ.get("RADAR_UPLOAD_URL", ""),
                    help="수집 후 업로드할 Worker 주소 (예: https://kmtca-radar-api.xxx.workers.dev/api/admin/notices)")
    ap.add_argument("--upload-secret", default=os.environ.get("RADAR_UPLOAD_SECRET", ""),
                    help="업로드 시크릿 (기본: 환경변수 RADAR_UPLOAD_SECRET)")
    ap.add_argument("--no-data-js", action="store_true",
                    help="data.js(공개 사본)를 만들지 않음 — 인증 모드로 전환한 뒤 GitHub Pages 공개 열람을 막을 때")
    args = ap.parse_args()
    REFRESH = args.refresh
    VERBOSE = not args.quiet
    WRITE_DATA_JS = not args.no_data_js

    notices: List[Dict[str, Any]] = []
    educations: List[Dict[str, Any]] = []

    log(f"■ 수집 시작 {datetime.now():%Y-%m-%d %H:%M:%S}  (fast={args.fast})")

    if not args.no_sanha and not args.tp_only:
        sanha = [
            ("NIPA", lambda: collect_nipa(notices, educations, args.fast, args.sanha_pages + 1, args.sanha_detail)),
            ("NIA", lambda: collect_nia(notices, educations, args.fast, args.sanha_pages, args.sanha_detail)),
            ("KISA", lambda: collect_kisa(notices, educations, args.fast, args.sanha_pages, args.sanha_detail)),
            ("KDATA", lambda: collect_kdata(notices, educations, args.fast, args.sanha_pages, args.sanha_detail)),
            ("TIPA", lambda: collect_tipa(notices, educations, args.fast, args.sanha_pages, args.sanha_detail)),
            ("bizlink", lambda: collect_bizlink(notices, educations, args.fast, args.sanha_detail)),
            ("KIBO", lambda: collect_kibo(notices, educations, args.fast, args.sanha_pages, args.sanha_detail)),
            ("KODMA", lambda: collect_kodma(notices, educations, args.fast, args.sanha_detail)),
            ("협력재단", lambda: collect_winwin(notices, educations, args.fast, args.sanha_detail)),
            ("특구진흥재단", lambda: collect_innopolis(notices, educations, args.fast, args.sanha_detail)),
            ("서울경제진흥원", lambda: collect_sba(notices, educations, args.fast, args.sanha_pages + 1, args.sba_detail)),
        ]
        for name, fn in sanha:
            if over_budget():
                log(f"    … 시간 예산 도달 — {name} 부터는 다음 실행에서")
                break
            try:
                log(f"    → {name} {fn()}건")
            except Exception as e:
                log(f"! {name} 실패: {e}")

    if not args.no_tp:
        tps = [
            ("경기TP", lambda: collect_gtp(notices, educations, args.fast, args.tp_pages, args.tp_detail)),
            ("서울TP", lambda: collect_seoultp(notices, educations, args.fast, args.tp_pages, args.tp_detail)),
            ("인천TP", lambda: collect_itp(notices, educations, args.fast, args.tp_detail)),
            ("층남TP", lambda: collect_ctp(notices, educations, args.fast)),
            ("부산TP", lambda: collect_btp(notices, educations, args.fast, args.tp_pages, args.tp_detail)),
            ("전국TP", lambda: collect_ktpa(notices, educations, args.fast, args.tp_pages)),
        ]
        for name, fn in tps:
            if over_budget():
                log(f"    … 시간 예산 도달 — TP {name} 부터는 다음 실행에서")
                break
            try:
                log(f"    → TP {name} {fn()}건")
            except Exception as e:
                log(f"! TP {name} 실패: {e}")

    if args.tp_only:
        # 로컬 점검용 — 운영 데이터 파일(data/notices.json·data.js)을 덮어쓰지 않는다.
        data = finalize(notices, educations)
        out = os.path.join(BASE_DIR, "tmp", "tp_only_test.json")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        s = data["meta"]["stats"]
        log("■ TP 점검 수집 완료")
        log(f"   전체 {s['total']}건 | 출처별 {s['bySource']}")
        log(f"   전문가모집 {s['expert']} · 수행기관·법인 {s['corp']} · 진행(마감일) {s['openDated']} · 마감 {s['closed']}")
        log(f"   결과 파일: {out}")
        return

    try:
        c = collect_kmtca(notices, educations, args.fast, args.kmtca_pages)
        log(f"    → 지도사회 공지 {c}")
    except Exception as e:
        log(f"! 지도사회 실패: {e}")

    try:
        n = collect_kstartup(notices, educations, args.fast, args.ks_detail)
        log(f"    → K-Startup {n}건")
    except Exception as e:
        log(f"! K-Startup 실패: {e}")

    try:
        n = collect_sbiz24(notices, educations, args.fast, args.sbiz_detail)
        log(f"    → 소상공인24 {n}건")
    except Exception as e:
        log(f"! 소상공인24 실패: {e}")

    try:
        n = collect_bizinfo(notices, educations, args.fast, args.biz_detail)
        log(f"    → 기업마당 {n}건")
    except Exception as e:
        log(f"! 기업마당 실패: {e}")

    if not args.no_g2b:
        try:
            n = collect_g2b(notices, educations, args.fast, args.g2b_days, args.g2b_max_pages)
            log(f"    → 나라장터(G2B) {n}건")
        except Exception as e:
            log(f"! 나라장터(G2B) 실패: {e}")

    data = finalize(notices, educations)
    write_outputs(data)

    if args.upload_url:
        if not args.upload_secret:
            log("! --upload-secret(또는 환경변수 RADAR_UPLOAD_SECRET)이 없어 업로드를 건너뜁니다.")
        else:
            upload_payload(data, args.upload_url, args.upload_secret)

    s = data["meta"]["stats"]
    log("■ 수집 완료")
    log(f"   전체 {s['total']}건 | 출처별 {s['bySource']}")
    log(f"   진행(마감일 확인) {s['openDated']} · 상시·날짜미상 {s['undated']} · 마감 {s['closed']}")
    log(f"   AX {s['ax']} · D-7 {s['d7']} · 전문가모집 {s['expert']}(진행·마감일확인 {s['expertOpenDated']}) "
        f"· 수행기관·법인 {s['corp']}(진행·마감일확인 {s['corpOpenDated']}) · 겸업리스크 {s['employmentRisk']} · 교육 {s['educations']}")
    log(f"   4대정보: 자격요건 {s['withEligibility']}건 · 제출서류 {s['withDocuments']}건")


if __name__ == "__main__":
    main()
