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

산출물
  data/notices.json     공고 원본 정제 데이터
  data/educations.json  실제 교육·양성과정 데이터 (공고와 매칭)
  data/meta.json        수집 통계·출처·수집시각
  data.js               index.html 이 파일:// 로 열려도 동작하도록 내장한 사본

사용
  python3 collect.py              # 전체 수집 (상세·첨부 포함)
  python3 collect.py --fast       # 목록만 (상세 생략, 빠른 확인)
  python3 collect.py --refresh    # 캐시 무시하고 새로 받기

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
START_TS = time.time()
TIME_BUDGET = 235          # 초. 남은 시간이 없으면 새 상세 수집을 멈추고 지금까지 모은 것으로 저장한다.


# ----------------------------------------------------------------------------
# 유틸
# ----------------------------------------------------------------------------
def over_budget() -> bool:
    return (time.time() - START_TS) > TIME_BUDGET


def log(msg: str) -> None:
    if VERBOSE:
        print(msg, flush=True)


def cache_path(key: str, ext: str = "html") -> str:
    safe = re.sub(r"[^0-9A-Za-z._-]+", "_", key)[:150]
    return os.path.join(CACHE_DIR, f"{safe}.{ext}")


def http_get(url: str, *, cache_key: Optional[str] = None, ext: str = "html",
             timeout: int = 30, binary: bool = False, allow_404: bool = True):
    """캐시 지원 GET. 반환: bytes | str | None"""
    if cache_key:
        p = cache_path(cache_key, ext)
        if os.path.exists(p) and not REFRESH:
            data = open(p, "rb").read()
            return data if binary else data.decode("utf-8", "replace")
    try:
        r = SESSION.get(url, timeout=timeout, headers={"Referer": url})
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

EXPERT_KEYS = ["전문가 모집", "전문가를 모집", "전문가 공모", "전문가 선정",
               "컨설턴트 모집", "컨설턴트를 모집", "컨설턴트 공모", "컨설턴트 선정",
               "평가위원", "심의위원", "자문위원", "자문단", "멘토 모집", "멘토단",
               "강사 모집", "강사단", "수행기관 모집", "수행기관 선정", "수행기관 공모",
               "위촉", "인력풀", "전문가 pool", "전문가 등록", "심사위원", "평가단",
               "컨설팅 위원", "위탁기관 모집", "전문위원"]
CORP_KEYS = ["개인사업자", "사업자등록", "사업자 등록", "법인사업자", "상근", "전담",
             "전일제", "용역계약", "용역 계약", "도급", "수행기관 등록", "기업진단기관",
             "컨설팅사", "컨설팅 회사", "업체 선정", "계약 체결"]
SUPPORT_KEYS = ["지원사업", "지원 사업", "바우처", "융자", "보조금", "수요기업", "참여기업 모집",
                "지원 공고", "지원공고", "컨설팅 지원", "컨설팅지원"]
EDU_KEYS = ["교육", "양성과정", "아카데미", "연수", "강좌", "과정 모집", "교육생", "아카데미",
            "실무교육", "특강", "세미나"]


def has_kw(text_low: str, kw: str) -> bool:
    """짧은 영문 약어(ai, ax, dx…)는 단어 경계로만 매칭해 'training' 같은 오탐을 막는다."""
    k = kw.lower()
    if re.fullmatch(r"[a-z0-9][a-z0-9\.\-]{0,4}", k):
        return re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", text_low) is not None
    return k in text_low


def classify(n: Dict[str, Any]) -> None:
    blob = " ".join(str(n.get(k) or "") for k in ("title", "summary", "eligibility", "category"))
    low = blob.lower()

    # --- AX 태그
    tags: List[str] = []
    for tag, keys in AX_RULES:
        if any(has_kw(low, k) for k in keys):
            tags.append(tag)
    n["axTags"] = tags

    # --- 성격
    nature = []
    title = n.get("title") or ""
    expert_score = sum(1 for k in EXPERT_KEYS if k in blob)
    if expert_score >= 1:
        nature.append("전문가모집")
    elif n["source"] == "kmtca" and re.match(r"\s*\[?(모집|공고|위촉)\]", title):
        # 지도사회 컨설팅 공지의 [모집] 관행
        nature.append("전문가모집")
    if any(k in blob for k in EDU_KEYS) and ("교육" in (n.get("title") or "") or "양성" in (n.get("title") or "")):
        nature.append("교육")
    if any(k in blob for k in SUPPORT_KEYS):
        nature.append("기업지원")
    if not nature:
        nature.append("기타")
    order = {"전문가모집": 0, "기업지원": 1, "교육": 2, "기타": 3}
    nature = sorted(dict.fromkeys(nature), key=lambda x: order.get(x, 9))
    n["nature"] = nature
    n["primaryNature"] = nature[0]

    # --- 겸업/재직 조건
    emp: List[str] = []
    part_time = any(k in blob for k in ["평가위원", "심의위원", "자문위원", "자문단", "멘토",
                                        "강사", "심사위원", "비상근", "위촉", "평가단"])
    full_time = any(k in blob for k in ["상근", "전담", "전일제", "풀타임"])
    corp_signal = any(k in blob for k in CORP_KEYS)
    if part_time and not full_time:
        emp.append("재직자 가능·평가/자문위원")
    if corp_signal and (full_time or "전문가모집" in nature or "컨설팅" in blob):
        emp.append("사업자·겸업주의")
    if "기업지원" in nature:
        emp.append("기업지원(컨설팅 연계)")
    n["employment"] = emp
    n["employmentRisk"] = ("사업자·겸업주의" in emp) and not any(
        e.startswith("재직자") for e in emp)

    # --- 사용자 관점 한 줄
    if "전문가모집" in nature and not n["employmentRisk"]:
        n["fit"] = "내가 지원 검토"
    elif n["employmentRisk"]:
        n["fit"] = "겸업 리스크"
    elif "기업지원" in nature:
        n["fit"] = "고객사 지원"
    elif "교육" in nature:
        n["fit"] = "내 교육"
    else:
        n["fit"] = "참고"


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

    # 첨부 문서에서 본문 확보 (PDF > HWPX)
    attach_text = ""
    for a in attaches[:3]:
        low = a["name"].lower()
        if not (low.endswith(".pdf") or low.endswith(".hwpx")):
            continue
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
            # 마감일: 본문/첨부에서 날짜 찾기
            if not rec["applyEnd"] and text_all:
                d = re.search(r"(?:마감|접수|모집|공모)[^\n]{0,30}?(20\d{2}[.\-/년]\s*\d{1,2}[.\-/월]\s*\d{1,2})", text_all)
                if d:
                    rec["applyEnd"] = smart_date(d.group(1))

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
            time.sleep(0.25)
            if logs % 40 == 0:
                log(f"      … K-Startup 상세 {logs}건")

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
        data = http_get(a["url"], cache_key=f"bizfile_{key}_{abs(hash(a['name'])) % 10**8}",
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
# 마무리: D-day, 정렬, 통계, 출력
# ----------------------------------------------------------------------------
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

    for n in notices:
        d = dday(n.get("applyEnd"))
        n["dday"] = d
        n["closed"] = bool(d is not None and d < 0)
        if d is None:
            n["ddayLabel"] = "상시" if not n.get("deadlineText") else shorten(n["deadlineText"], 12)
        elif d < 0:
            n["ddayLabel"] = "마감"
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
        "expert": sum(1 for n in notices if "전문가모집" in n.get("nature", [])),
        "expertSafe": sum(1 for n in notices if "전문가모집" in n.get("nature", [])
                          and not n.get("employmentRisk")),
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
    # 파일:// 로 열어도 동작하도록 data.js 내장
    payload = json.dumps({"meta": data["meta"], "notices": data["notices"],
                          "educations": data["educations"]}, ensure_ascii=False)
    with open(os.path.join(BASE_DIR, "data.js"), "w", encoding="utf-8") as f:
        f.write("window.RADAR_DATA=" + payload + ";")
    size = os.path.getsize(os.path.join(BASE_DIR, "data.js"))
    log(f"  · data.js {size/1024/1024:.2f} MB")


def main() -> None:
    global REFRESH, VERBOSE
    ap = argparse.ArgumentParser(description="경영지도사·AX 공고 레이더 수집기")
    ap.add_argument("--fast", action="store_true", help="목록만 수집 (상세·첨부 생략)")
    ap.add_argument("--refresh", action="store_true", help="캐시 무시")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--sbiz-detail", type=int, default=120, help="소상공인24 상세 수집 건수")
    ap.add_argument("--biz-detail", type=int, default=90, help="기업마당 상세 수집 건수")
    ap.add_argument("--ks-detail", type=int, default=400, help="K-Startup 상세 수집 건수")
    ap.add_argument("--kmtca-pages", type=int, default=5, help="지도사회 게시판 최대 페이지")
    args = ap.parse_args()
    REFRESH = args.refresh
    VERBOSE = not args.quiet

    notices: List[Dict[str, Any]] = []
    educations: List[Dict[str, Any]] = []

    log(f"■ 수집 시작 {datetime.now():%Y-%m-%d %H:%M:%S}  (fast={args.fast})")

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

    data = finalize(notices, educations)
    write_outputs(data)

    s = data["meta"]["stats"]
    log("■ 수집 완료")
    log(f"   전체 {s['total']}건 | 출처별 {s['bySource']}")
    log(f"   AX {s['ax']} · D-7 {s['d7']} · 전문가모집 {s['expert']}(재직자가능 {s['expertSafe']}) "
        f"· 겸업리스크 {s['employmentRisk']} · 교육 {s['educations']}")
    log(f"   4대정보: 자격요건 {s['withEligibility']}건 · 제출서류 {s['withDocuments']}건")


if __name__ == "__main__":
    main()
