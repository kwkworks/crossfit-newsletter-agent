"""
크로스핏 뉴스레터 에이전트 (LangGraph)

나는 취미로 운동하는 크로스핏 박스 회원에게 대회·훈련·영양/연구·국내 크로스핏 소식을
매일 아침 Discord로 보낸다. 독자는 이 소식을 보고 오늘 운동에 바로 적용하고,
대회 참가를 결정하고, 박스에서 이야깃거리를 얻고, 잘못된 상식을 거를 수 있다.

흐름:  collect → select → summarize → review ─(다시 쓸 요약 있음)→ summarize
                                              └(없음)→ publish

실행:
  python newsletter.py                 # 전체 실행 후 Discord 발행
  python newsletter.py --dry-run       # 발행 대신 화면에 출력 (모양 확인용)
  python newsletter.py --collect-only  # 수집만 해서 소스 상태 확인 (키 불필요)
  python newsletter.py --inject-error  # 첫 요약에 일부러 틀린 정보를 넣어 검수가 잡는지 확인
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
import urllib.robotparser
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TypedDict
from urllib.parse import urlparse

import feedparser
import requests
from dotenv import load_dotenv

load_dotenv()
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")  # Windows 콘솔에서 한글·특수문자 깨짐 방지

# ──────────────────────────────────────────────────────────────────────────
# 설정
# ──────────────────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).parent
LOG_DIR = BASE_DIR / "logs"
HISTORY_FILE = BASE_DIR / "sent_history.json"

UA = {"User-Agent": "crossfit-newsletter-study/0.1 (educational project)"}
AI_AGENT = "GPTBot"  # 원문을 OpenAI에 넣으므로 사이트가 AI 수집을 막았는지도 확인
KST = timezone(timedelta(hours=9))

NEWS_DAYS_BACK = 3      # 뉴스·블로그: 최근 3일 (매일 발행이지만 주말 공백·중복 제거를 감안)
PAPER_DAYS_BACK = 14    # 논문: 하루에 0~1건이라 2주 창으로 모음
MIN_PICK, MAX_PICK = 3, 5
MAX_PER_CATEGORY = 2    # 한 분야가 뉴스레터를 독점하지 않게
SELECT_THRESHOLD = 4    # 네 가지 독자 행동 점수(0~3) 합이 4 이상이어야 후보
MAX_REWRITES = 2        # 검수 실패 시 다시 쓰는 최대 횟수, 넘기면 건너뜀
FULLTEXT_MIN_CHARS = 500  # 받은 요약이 이보다 짧으면 원문을 가져와 근거에 더함

CATEGORIES = ["대회", "훈련", "영양·회복·연구", "국내"]
CATEGORY_COLOR = {"대회": 0xE74C3C, "훈련": 0x3498DB, "영양·회복·연구": 0x2ECC71, "국내": 0xF1C40F}
# 인사이트 칸 이름: '나에게 의미'가 와닿지 않는다는 독자 의견으로 분야마다 맞는 이름을 씀
INSIGHT_LABEL = {"훈련": "🎯 훈련 목적", "대회": "🏁 참가 포인트",
                 "영양·회복·연구": "🔬 운동에 주는 의미", "국내": "📍 참여 포인트"}

RELEVANCE_KEYWORDS = [
    "crossfit", "cross fit", "크로스핏", "functional fitness", "functional training",
    "hift", "high-intensity functional", "wod", "와드", "fitness championship",
    "fitness project", "rogue invitational", "wodapalooza", "hyrox", "하이록스",
]

SELECTION_CRITERIA = (
    "취미로 운동하는 크로스핏 박스 회원이 "
    "(1) 오늘 운동에 바로 적용할 수 있거나, "
    "(2) 대회 참가·신청을 결정하는 데 필요하거나, "
    "(3) 박스에서 이야기할 만한 화제이거나, "
    "(4) 운동·영양에 대한 잘못된 상식을 근거로 바로잡아 주는 소식을 고른다. "
    "크로스핏·기능성 피트니스와 무관하거나, 광고·홍보·회원 모집이 목적이거나, "
    "근거 없이 주장만 있는 글은 뺀다."
)


# ──────────────────────────────────────────────────────────────────────────
# 공통 도구
# ──────────────────────────────────────────────────────────────────────────
def clean(text: str | None) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    return re.sub(r"\s+", " ", text).strip()


def now_kst() -> datetime:
    return datetime.now(KST)


def parse_date(value) -> datetime | None:
    if not value:
        return None
    try:
        if isinstance(value, time.struct_time):
            return datetime(*value[:6], tzinfo=timezone.utc)
        if re.fullmatch(r"\d{8}", value):  # 네이버 블로그 postdate: 20261221
            return datetime.strptime(value, "%Y%m%d").replace(tzinfo=KST)
        return parsedate_to_datetime(value)
    except Exception:
        return None


_RELEVANCE_RE = re.compile(
    "|".join(rf"\b{re.escape(k)}\b" if k.isascii() else re.escape(k) for k in RELEVANCE_KEYWORDS))


def is_relevant(text: str) -> bool:
    # 영어 키워드는 단어 경계로 비교 ("wod"가 "wood", "Woodward"에 걸리지 않게)
    return bool(_RELEVANCE_RE.search(text.lower()))


def norm_title(t: str) -> str:
    return re.sub(r"[^0-9a-z가-힣]", "", t.lower())[:40]


_robots_cache: dict[str, urllib.robotparser.RobotFileParser | None] = {}


def robots_allows(url: str) -> bool:
    """robots.txt가 이 URL 수집을 허용하는지 확인. robots.txt를 못 읽으면 보수적으로 거부."""
    host = urlparse(url)
    key = f"{host.scheme}://{host.netloc}"
    if key not in _robots_cache:
        rp = urllib.robotparser.RobotFileParser()
        try:
            r = requests.get(key + "/robots.txt", headers=UA, timeout=10)
            if r.status_code in (401, 403):
                rp = None            # robots.txt조차 막혀 있으면 수집하지 않음
            elif r.status_code >= 400:
                rp.allow_all = True  # robots.txt가 없으면(404) 제한 없음
            else:
                rp.parse(r.text.splitlines())
        except Exception:
            rp = None
        _robots_cache[key] = rp
    rp = _robots_cache[key]
    # 우리 봇이 허용되는지 + 가져온 글을 LLM에 넣으므로 AI 수집기(GPTBot)도 허용되는지 함께 확인
    # (예: 네이버 블로그는 일반 수집은 허용하지만 GPTBot·ClaudeBot 등은 명시적으로 막는다)
    return bool(rp and rp.can_fetch(UA["User-Agent"], url) and rp.can_fetch(AI_AGENT, url))


# ──────────────────────────────────────────────────────────────────────────
# LLM
# ──────────────────────────────────────────────────────────────────────────
_client = None


def llm_json(system: str, user: str, temperature: float = 0.2) -> dict:
    """JSON으로만 답하게 해서 파싱. 일시 오류는 3번까지 재시도."""
    global _client
    if _client is None:
        from openai import OpenAI
        _client = OpenAI()
    model = os.getenv("OPENAI_MODEL", "gpt-4.1-mini")
    last_err = None
    for attempt in range(3):
        try:
            resp = _client.chat.completions.create(
                model=model,
                temperature=temperature,
                response_format={"type": "json_object"},
                messages=[{"role": "system", "content": system},
                          {"role": "user", "content": user}],
            )
            return json.loads(resp.choices[0].message.content)
        except Exception as e:  # 네트워크·파싱 오류
            last_err = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"LLM 호출 실패: {last_err}")


# ──────────────────────────────────────────────────────────────────────────
# 상태
# ──────────────────────────────────────────────────────────────────────────
class State(TypedDict, total=False):
    articles: list[dict]        # 수집된 원자료
    collect_log: dict           # 소스별 수집 건수·오류
    scored: list[dict]          # 선별 점수 (탈락 포함)
    picked: list[dict]          # 선택된 소식 + 요약 + 검수 상태
    round: int                  # 요약/검수 반복 횟수
    review_log: list[dict]      # 검수 기록 (실패·재작성 포함)
    publish_result: dict
    options: dict


# ══════════════════════════════════════════════════════════════════════════
# 1단계. 자료 수집
#   직접 발표하는 곳(CrossFit 공식: WOD·대회, PubMed: 연구) + 취재하는 곳(The Barbell Spin: 대회)을
#   섞어 빠지는 소식을 줄인다.
#   RSS·사이트맵·원문은 실행 때마다 robots.txt(AI 수집기 규칙 포함)를 확인한다.
# ══════════════════════════════════════════════════════════════════════════
def fetch_barbell_spin() -> list[dict]:
    """The Barbell Spin RSS: 대회 소식. 요약이 400~500자로 사실 위주라 근거로 쓰기 좋음."""
    feed = "https://thebarbellspin.com/feed/"
    if not robots_allows(feed):  # 사이트 정책이 바뀌면 자동으로 멈춤
        raise RuntimeError("robots.txt가 피드 수집을 허용하지 않음")
    r = requests.get(feed, headers=UA, timeout=20)
    r.raise_for_status()
    out = []
    for e in feedparser.parse(r.content).entries:
        out.append({
            "source": "The Barbell Spin", "source_type": "RSS", "category_hint": "대회",
            "title": clean(e.get("title")), "url": e.get("link"),
            "published": parse_date(e.get("published_parsed")),
            "summary": clean(e.get("summary")), "fulltext_allowed": True,
        })
    return out


def fetch_pubmed() -> list[dict]:
    """PubMed E-utilities(공식 API): 크로스핏·HIFT 논문. 초록 전체가 근거가 됨.
    eutils 도메인의 robots.txt는 'Disallow: /'지만 이는 웹 크롤러용이고, E-utilities는 NCBI가
    프로그램 접근용으로 공개한 API라 API 이용 지침(초당 3회 이하, tool 이름 명시)을 따른다.
    한 번 실행에 2회만 호출한다."""
    term = ('(crossfit[tiab] OR "high-intensity functional training"[tiab] '
            'OR "functional fitness"[tiab]) AND hasabstract')
    base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    r = requests.get(f"{base}/esearch.fcgi", timeout=20, params={
        "db": "pubmed", "term": term, "reldate": PAPER_DAYS_BACK, "datetype": "edat",
        "retmode": "json", "retmax": 20, "tool": "crossfit-newsletter-study"})
    r.raise_for_status()
    ids = r.json()["esearchresult"]["idlist"]
    if not ids:
        return []
    x = requests.get(f"{base}/efetch.fcgi", timeout=30, params={
        "db": "pubmed", "id": ",".join(ids), "retmode": "xml",
        "tool": "crossfit-newsletter-study"})
    x.raise_for_status()
    out = []
    for art in ET.fromstring(x.content).iter("PubmedArticle"):
        pmid = art.findtext(".//PMID")
        title = clean("".join(art.find(".//ArticleTitle").itertext()))
        parts = []
        for ab in art.iter("AbstractText"):
            label = ab.get("Label")
            txt = clean("".join(ab.itertext()))
            parts.append(f"{label}: {txt}" if label else txt)
        journal = art.findtext(".//Journal/Title") or ""
        out.append({
            "source": "PubMed", "source_type": "API", "category_hint": "영양·회복·연구",
            "title": title, "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
            "published": now_kst(),  # esearch가 이미 최근 14일로 걸렀음
            "summary": f"[{journal}] " + " ".join(parts), "fulltext_allowed": False,
        })
    return out


# 네이버 검색 API(뉴스·블로그)는 제외했다.
#  - 2026-07-31부터 개발자센터 신규 신청이 중단되고 NAVER API HUB(네이버 클라우드)로 이관됨 → 결제수단(카드) 등록 필수
#  - 2026-09-07 시행 약관이 검색 API 데이터를 AI에 입력하는 것을 금지(보도 기준) → LLM으로 선별·요약하는 이 에이전트와 맞지 않음
#  - 네이버 블로그 robots.txt도 GPTBot·ClaudeBot 등 AI 수집기를 명시적으로 막는다


# Google 뉴스 RSS 검색은 robots.txt(Disallow: /, /rss는 허용 목록에 없음)가 막아서 제외했다.


CROSSFIT_SITEMAPS = {
    # 사이트맵 이름: 분야 힌트
    "essentials": "훈련",   # 공식 기사 (코치·회원 이야기, 훈련 팁)
    "sport": "대회",        # 공식 대회 소식 (Open, Semifinals, Games)
}
CROSSFIT_MAX_PAGES = 8      # 한 번 실행에 가져오는 페이지 수 상한 (사이트 부담 줄이기)


def _crossfit_page(url: str) -> tuple[str, str, str | None]:
    """crossfit.com 페이지에서 제목·본문·게시일 추출. 서버가 charset을 안 알려 줘서 바이트로 넘김."""
    import trafilatura
    time.sleep(1)  # 연속 요청 간격
    r = requests.get(url, headers=UA, timeout=20)
    r.raise_for_status()
    meta = trafilatura.extract_metadata(r.content)
    body = trafilatura.extract(r.content) or ""
    return (meta.title if meta and meta.title else ""), body, (meta.date if meta else None)


def fetch_crossfit_official() -> list[dict]:
    """CrossFit 공식 홈페이지: RSS가 없어서(/feed는 일반 웹페이지) 사이트맵으로 새 글 후보를 찾는다.
    robots.txt는 /essentials, /sport, 오늘의 WOD 페이지 수집을 허용한다(실행 때마다 다시 확인).
    받은 요약이 따로 없으므로 본문을 추출해 근거로 쓴다(그대로 발행하지 않음)."""
    cutoff = (now_kst() - timedelta(days=NEWS_DAYS_BACK)).date().isoformat()
    targets = []  # (url, category_hint)

    # 오늘의 WOD: URL이 날짜(YYMMDD)라서 오늘 날짜로 바로 찾음.
    # 사이트맵에는 며칠 뒤 WOD까지 미리 올라와 있어서 lastmod 대신 URL 날짜를 쓴다.
    today = now_kst()
    wod_url = f"https://www.crossfit.com/{today:%y%m%d}"
    targets.append((wod_url, "훈련"))

    for name, hint in CROSSFIT_SITEMAPS.items():
        try:  # 사이트맵 하나가 실패해도 오늘의 WOD와 다른 사이트맵은 계속
            xml = requests.get(f"https://www.crossfit.com/{name}-sitemap.xml", headers=UA, timeout=20).text
        except Exception:
            continue
        for loc, lastmod in re.findall(r"<loc>(.*?)</loc>\s*<lastmod>(.*?)</lastmod>", xml):
            if lastmod[:10] >= cutoff:  # lastmod는 '후보'를 좁히는 데만 쓰고, 게시일은 페이지에서 다시 확인
                targets.append((loc, hint))

    out = []
    for url, hint in targets[:CROSSFIT_MAX_PAGES]:
        if not robots_allows(url):
            continue
        try:
            title, body, page_date = _crossfit_page(url)
        except Exception:
            continue
        if len(body) < 200:
            continue
        if url == wod_url:
            published = today
            title = f"CrossFit 오늘의 WOD ({today:%Y-%m-%d})"
        else:
            # 사이트맵 lastmod는 수정일이라 게시일과 다를 수 있음(Invictus는 528개 글이 같은 lastmod였음)
            # → 페이지 메타데이터의 게시일로 다시 거른다. 게시일을 못 찾으면 넣지 않는다.
            if not page_date or page_date[:10] < cutoff:
                continue
            published = datetime.fromisoformat(page_date[:10]).replace(tzinfo=KST)
        out.append({
            "source": "CrossFit 공식", "source_type": "사이트맵+본문", "category_hint": hint,
            "title": clean(title), "url": url, "published": published,
            "summary": body[:4000], "fulltext_allowed": False,  # 이미 본문이 근거
        })
    return out


SOURCES = {
    "CrossFit 공식": fetch_crossfit_official,
    "The Barbell Spin": fetch_barbell_spin,
    "PubMed": fetch_pubmed,
}


def load_history() -> set[str]:
    if HISTORY_FILE.exists():
        return set(json.loads(HISTORY_FILE.read_text(encoding="utf-8")))
    return set()


def collect_node(state: State) -> State:
    print("\n[1/5] 수집")
    sent = load_history()
    cutoff = now_kst() - timedelta(days=NEWS_DAYS_BACK)
    log, articles, seen_titles = {}, [], set()
    for name, fn in SOURCES.items():
        stat = {"raw": 0, "kept": 0, "dropped": {}}
        try:
            items = fn()
        except Exception as e:  # 한 소스가 죽어도 나머지로 계속 진행
            stat["error"] = str(e)[:200]
            log[name] = stat
            print(f"  - {name}: 오류 → {stat['error']}")
            continue
        stat["raw"] = len(items)
        for a in items:
            reason = None
            if not a["url"] or a["url"] in sent:
                reason = "이미 발송함"
            elif a["published"] and a["published"] < cutoff and a["source"] != "PubMed":
                reason = f"{NEWS_DAYS_BACK}일 이전 글"
            elif not is_relevant(a["title"] + " " + a["summary"]):
                reason = "크로스핏 키워드 없음"
            elif norm_title(a["title"]) in seen_titles:
                reason = "다른 소스와 중복"
            if reason:
                stat["dropped"][reason] = stat["dropped"].get(reason, 0) + 1
                continue
            seen_titles.add(norm_title(a["title"]))
            a["id"] = f"a{len(articles):03d}"
            a["published"] = a["published"].isoformat() if a["published"] else None
            articles.append(a)
            stat["kept"] += 1
        log[name] = stat
        print(f"  - {name}: 받은 {stat['raw']}건 → 남은 {stat['kept']}건 (제외 {stat['dropped']})")
    print(f"  = 수집 완료 {len(articles)}건")
    return {"articles": articles, "collect_log": log}


# ══════════════════════════════════════════════════════════════════════════
# 2단계. 자료 선별 — 한 건씩 점수 매기기
#   네 가지 독자 행동은 기사끼리 비교하지 않아도 판단할 수 있으므로 건별로 채점한다.
#   점수와 탈락 이유를 모두 로그에 남겨 기준대로 골랐는지 확인할 수 있게 한다.
# ══════════════════════════════════════════════════════════════════════════
SCORE_SYSTEM = f"""너는 크로스핏 뉴스레터 편집자다. 선별 기준은 다음과 같다.
{SELECTION_CRITERIA}

기사 한 건을 받아 아래 JSON으로만 답하라.
{{
  "relevant": true/false,          // 크로스핏·기능성 피트니스와 직접 관련 있는가
  "promotional": true/false,       // 광고·홍보·회원 모집·할인 안내가 주목적인가
  "scores": {{
    "apply_today": 0-3,            // 오늘 운동에 바로 적용할 수 있는가
    "competition_decision": 0-3,   // 대회 참가·신청 결정에 도움이 되는가
    "box_talk": 0-3,               // 박스에서 이야기할 만한 화제인가
    "myth_busting": 0-3            // 잘못된 상식을 근거로 바로잡는가
  }},
  "category": "{'|'.join(CATEGORIES)}",
  "reason": "한국어 한 문장. 점수를 준 이유 또는 빼야 하는 이유"
}}
점수는 기사에 실제로 쓰인 내용만 보고 매긴다. 제목만 자극적이고 내용이 없으면 낮게 준다.

점수 기준 (독자는 선수가 아니라 취미로 운동하는 박스 회원이다)
- apply_today: 3=오늘 박스에서 그대로 해 볼 수 있는 운동·방법 / 2=구체적이지만 준비가 필요 / 1=간접 참고 / 0=없음
- competition_decision: 3=일반 회원이 참가·신청할 수 있는 대회(Open, 지역·국내 대회)의 일정·신청·규정 / 2=일반 회원 참가 대회의 예고 / 1=일반인은 참가할 수 없는 프로·엘리트 대회 소식 / 0=없음
- box_talk: 3=회원 대부분이 알 만한 큰 소식 / 2=관심 있는 사람끼리 이야기할 거리 / 1=좁은 관심사 / 0=없음
- myth_busting: 3=흔한 오해를 연구 결과로 직접 반박 / 2=근거로 통념을 보완 / 1=약간 관련 / 0=없음
category: 논문·연구는 '영양·회복·연구', 운동 방법·WOD는 '훈련', 대회는 '대회', 한국 소식은 '국내'."""


def score_one(a: dict) -> dict:
    user = (f"출처: {a['source']}\n제목: {a['title']}\n"
            f"요약: {a['summary'][:1500]}")
    try:
        r = llm_json(SCORE_SYSTEM, user, temperature=0)
        s = r.get("scores", {})
        total = sum(int(s.get(k, 0)) for k in
                    ("apply_today", "competition_decision", "box_talk", "myth_busting"))
        cat = r.get("category") if r.get("category") in CATEGORIES else a["category_hint"]
        if a["source"] == "PubMed":  # 논문은 내용이 운동법이어도 '연구'로 고정 (1차 실행에서 '훈련'으로 분류돼 훈련 정원을 차지함)
            cat = "영양·회복·연구"
        return {"id": a["id"], "title": a["title"], "source": a["source"], "category": cat,
                "relevant": bool(r.get("relevant")), "promotional": bool(r.get("promotional")),
                "scores": s, "total": total, "reason": r.get("reason", "")}
    except Exception as e:
        return {"id": a["id"], "title": a["title"], "source": a["source"],
                "category": a["category_hint"], "relevant": None, "promotional": False,
                "scores": {}, "total": 0, "reason": f"채점 실패: {e}"}


def select_node(state: State) -> State:
    print("\n[2/5] 선별 (한 건씩 점수 매기기)")
    articles = state["articles"]
    with ThreadPoolExecutor(max_workers=5) as ex:
        scored = list(ex.map(score_one, articles))

    # 1차: 기준 미달 탈락
    candidates = []
    for s in scored:
        if s["relevant"] is None:  # API 오류 등으로 채점을 못 한 경우를 '무관'과 구분해 기록
            s["decision"] = "탈락: 채점 실패(오류)"
        elif not s["relevant"]:
            s["decision"] = "탈락: 크로스핏과 무관"
        elif s["promotional"]:
            s["decision"] = "탈락: 광고·홍보"
        elif s["total"] < SELECT_THRESHOLD:
            s["decision"] = f"탈락: 점수 {s['total']} < 기준 {SELECT_THRESHOLD}"
        else:
            s["decision"] = "후보"
            candidates.append(s)

    # 2차: 점수순으로 고르되 한 분야 최대 MAX_PER_CATEGORY건
    candidates.sort(key=lambda s: s["total"], reverse=True)
    picked_ids, per_cat = [], {}
    for s in candidates:
        if len(picked_ids) >= MAX_PICK:
            s["decision"] = f"탈락: 정원 {MAX_PICK}건 초과"
            continue
        if per_cat.get(s["category"], 0) >= MAX_PER_CATEGORY:
            s["decision"] = f"탈락: '{s['category']}' 분야 {MAX_PER_CATEGORY}건 초과"
            continue
        per_cat[s["category"]] = per_cat.get(s["category"], 0) + 1
        picked_ids.append(s["id"])
        s["decision"] = "선택"

    by_id = {a["id"]: a for a in articles}
    score_by_id = {s["id"]: s for s in scored}
    picked = []
    for pid in picked_ids:
        item = dict(by_id[pid])
        item["category"] = score_by_id[pid]["category"]
        item["score"] = score_by_id[pid]["total"]
        item["status"] = "pending"   # pending → pass / rewrite / skipped
        item["attempts"] = 0
        picked.append(item)

    for s in sorted(scored, key=lambda s: -s["total"]):
        mark = "✅" if s["decision"] == "선택" else "  "
        print(f"  {mark} [{s['total']:>2}] {s['category']:<8} {s['title'][:55]} — {s['decision']}")
    if len(picked) < MIN_PICK:
        print(f"  ! 기준을 넘은 소식이 {len(picked)}건 (목표 {MIN_PICK}~{MAX_PICK}건). 억지로 채우지 않음.")
    return {"scored": scored, "picked": picked, "round": 0, "review_log": []}


# ══════════════════════════════════════════════════════════════════════════
# 3단계. 요약과 인사이트
#   먼저 RSS/API가 준 요약을 근거로 쓰고, 그것이 짧거나 잘려 있으면
#   (robots.txt가 허용할 때만) 원문을 가져와 근거에 더한다. 원문은 근거로만 쓰고 그대로 발행하지 않는다.
# ══════════════════════════════════════════════════════════════════════════
CATEGORY_FIELDS = {
    "대회": "대회 이름, 날짜·기간, 장소, 참가·신청 방법이나 마감(있다면), 결과(있다면)",
    "훈련": "어떤 동작·훈련법인지, 구체적인 방법(세트·반복·시간 등), 누구에게 맞는지",
    "영양·회복·연구": "연구 대상(누구, 몇 명), 무엇을 비교했는지, 주요 결과, 연구의 한계",
    "국내": "언제·어디서·누가, 무슨 일인지, 독자가 참여할 수 있는지",
}


def build_evidence(item: dict) -> None:
    """근거 자료를 정한다: 받은 요약 → 부족하면 원문 추가."""
    evidence = item["summary"]
    if item.get("source_type") == "사이트맵+본문":  # RSS가 없는 소스는 처음부터 본문이 근거
        item["evidence_source"] = "공식 페이지 본문"
        item["evidence"] = evidence
        return
    item["evidence_source"] = "RSS/API 요약"
    too_short = len(evidence) < FULLTEXT_MIN_CHARS
    truncated = bool(re.search(r"(\[…\]|\[\.\.\.\]|…|\.\.\.)\s*(The post .*)?$", evidence))
    if (too_short or truncated) and item.get("fulltext_allowed"):
        if robots_allows(item["url"]):
            try:
                import trafilatura
                page = requests.get(item["url"], headers=UA, timeout=20)
                # page.text는 서버가 charset을 안 알려 주면 글자가 깨짐 → 바이트로 넘겨 trafilatura가 판단
                body = trafilatura.extract(page.content) if page.ok else None
                if body and len(body) > len(evidence):
                    evidence = f"{evidence}\n\n[원문 발췌]\n{body[:6000]}"
                    item["evidence_source"] = "RSS/API 요약 + 원문"
                else:
                    item["evidence_source"] = "RSS/API 요약 (원문 본문 추출 실패)"
            except Exception as e:
                item["evidence_source"] = f"RSS/API 요약 (원문 가져오기 실패: {type(e).__name__})"
        else:
            item["evidence_source"] = "RSS/API 요약 (robots.txt가 원문 수집 불허)"
    item["evidence"] = evidence


SUMMARY_SYSTEM = """너는 취미로 운동하는 크로스핏 박스 회원에게 보내는 한국어 뉴스레터를 쓴다.
반드시 '근거 자료'에 있는 내용만 쓴다. 근거에 없는 숫자·날짜·이름·주장을 만들지 않는다.
숫자와 단위는 근거 자료에 적힌 그대로 쓴다(155-lb를 kg로, 15 feet를 m로 바꾸지 말 것. 계산·환산 금지).
연구라면 상관관계를 인과관계처럼 쓰지 않고, 표본이 작거나 예비 연구면 그렇게 밝힌다.
연구 대상이 누구인지(예: 오버헤드 종목 선수 18명, 노인) 밝히고, 그 결과를 크로스핏 회원 전체에 그대로 적용하지 않는다.
대조군이 없거나 두 방법만 비교한 연구에서 '효과가 있다'고 단정하지 않는다.
연구 대상은 METHODS(방법)에 적힌 문장 그대로 옮긴다. BACKGROUND(배경)에 나온 집단을 연구 대상으로 쓰지 않는다
(예: 배경에 "크로스핏 선수에게 흔하다"고 있어도, 방법에 "참가자 24명"만 있으면 '크로스핏 선수 24명'이라고 쓰지 않는다).
원문 동사의 강도를 그대로 옮긴다: associated with → '~와 관련이 있었다', may → '~일 수 있다'.
원문에 effective/efficacy가 없으면 '효과적', '효과가 있다'라고 쓰지 않는다.
의학·해부학·운동 용어는 정확한 한국어 용어로 옮긴다(예: subacromial=견봉하, rotator cuff=회전근개). 확실하지 않으면 영어를 괄호에 함께 쓴다.

insight 쓰는 법
- 독자는 선수가 아니라 취미로 운동하는 박스 회원이다. 그 사람이 실제로 할 수 있는 행동 하나를 구체적으로 쓴다
  (예: "더블언더가 자주 끊긴다면 처음부터 나눠서 하는 편이 박스 점프까지 리듬을 지키기 쉽다",
   "프로 리그라 직접 참가할 대회는 아니니, 좋아하는 선수가 있다면 결과 정도만 챙겨 보자").
  예시 문장을 그대로 쓰지 말고, 예시에 없는 숫자를 지어내지 않는다.
- "박스 대화 소재로 활용할 수 있다", "참고할 수 있다" 같은 어느 기사에나 붙는 문장은 쓰지 않는다.
- 근거 자료에 없는 새 사실은 넣지 않는다. 조언은 근거에서 자연스럽게 따라 나오는 것만.
- 연구라면 insight에 대상을 밝히고 조건을 붙인다. 대상은 key_facts의 '연구 대상'과 똑같이 쓴다
  (형식: "[METHODS에 적힌 대상] 대상 소규모 연구라, 비슷한 [조건]이 있다면 …").
  대상에 '크로스핏'을 붙이는 것은 METHODS에 크로스핏 참여자라고 적혀 있을 때만.
- key_facts의 value는 한국어로 쓴다. 원문 문장을 그대로 옮기지 않는다(원문은 evidence_quote에만).

아래 JSON으로만 답하라.
{
  "headline": "한국어 제목 (40자 이내)",
  "summary": "핵심 내용 2~3문장",
  "insight": "위 규칙에 따른 1~2문장",
  "key_facts": [
    {"label": "항목 이름", "value": "한국어로 쓴 값(동작 이름 등 고유명사는 영어 병기 가능)", "evidence_quote": "근거 자료에서 그대로 복사한 원문 구절(번역하지 말 것)"}
  ]
}
key_facts는 2~4개. evidence_quote는 반드시 근거 자료에 글자 그대로 있는 구절이어야 한다."""


def is_official_training(item: dict) -> bool:
    return item.get("source") == "CrossFit 공식" and item.get("category") == "훈련"


# 박스에서는 동작·운동 방식을 영어로 부르므로 원문 표기를 그대로 두고, 해석은 '훈련 목적' 칸에만 쓴다 (독자 요청)
WOD_RULES = """
[CrossFit 공식 훈련 글 규칙 — 아래가 앞의 지침보다 우선한다]
- headline, summary, key_facts의 value에서 동작 이름과 운동 방식(rounds for time, AMRAP, EMOM, reps, 무게·높이 단위)은
  근거 자료의 영어 표기를 그대로 쓴다. 번역하지 않는다. 예: "25 double-unders", "1 legless rope climb to 15 feet", "♀ 24-inch box".
- key_facts는 운동 구성(기본), 남녀 기준, 난이도별 옵션(Intermediate/Beginner)처럼 원문 처방을 영어 그대로 담는다.
- summary는 한국어 문장 틀에 영어 처방을 넣는다. 예: "오늘 WOD는 10 rounds for time: 25 double-unders, 5 box jumps, …".
- insight(화면에는 '훈련 목적'으로 표시)는 한국어로만 쓴다. 두 가지를 담는다.
  ① 이 WOD가 무엇을 단련하려는지와 어떻게 하라고 하는지 — 근거 자료의 Stimulus and Strategy 부분을 한국어로 풀어 쓴다.
  ② 낯선 동작의 뜻 — 예: legless rope climb은 다리를 쓰지 않고 팔과 상체 힘만으로 로프를 오르는 동작.
  3~4문장까지 써도 된다.
  박스에서 쓰는 말로 쓴다: grip → '그립(악력)', pace → '페이스', transition → '동작 전환', scale → '스케일(난이도 조절)'.
"""


def summarize_one(item: dict) -> None:
    if "evidence" not in item:
        build_evidence(item)
    feedback = ""
    if item.get("problems"):
        feedback = ("\n\n[이전 요약이 검수에서 떨어진 이유 — 반드시 고칠 것]\n- "
                    + "\n- ".join(item["problems"]))
    extra = ""
    if is_official_training(item):
        extra = WOD_RULES
    user = (f"분야: {item['category']}\n이 분야에서 독자가 알고 싶어 하는 정보: "
            f"{CATEGORY_FIELDS[item['category']]}\n출처: {item['source']}\n"
            f"원제목: {item['title']}\n{extra}\n[근거 자료]\n{item['evidence']}{feedback}")
    item["draft"] = llm_json(SUMMARY_SYSTEM, user, temperature=0.3)
    item["attempts"] += 1


def summarize_node(state: State) -> State:
    rnd = state.get("round", 0) + 1
    print(f"\n[3/5] 요약·인사이트 (라운드 {rnd})")
    todo = [p for p in state["picked"] if p["status"] in ("pending", "rewrite")]
    for item in todo:
        try:
            summarize_one(item)
            print(f"  - {item['draft'].get('headline', '')}  (근거: {item['evidence_source']})")
        except Exception as e:
            item["status"] = "skipped"
            item["problems"] = [f"요약 생성 실패: {e}"]
            print(f"  - 요약 실패 → 건너뜀: {item['title'][:50]}")

    # --inject-error: 첫 라운드 첫 요약에 틀린 숫자와 근거 없는 주장을 일부러 넣는다
    if state.get("options", {}).get("inject_error") and rnd == 1 and todo:
        d = todo[0].get("draft")
        if d:
            d["summary"] += " 이 소식으로 참가자 수가 9,999명으로 늘었고 세계 기록도 새로 세워졌다."
            if d.get("key_facts"):
                d["key_facts"][0]["evidence_quote"] = "this sentence does not exist in the source"
            todo[0]["injected_error"] = True
            print(f"  ! [테스트] '{d.get('headline')}' 요약에 틀린 정보를 일부러 넣음")
    return {"picked": state["picked"], "round": rnd}


# ══════════════════════════════════════════════════════════════════════════
# 4단계. 자동 검수
#   ① 코드 검사: 요약 속 숫자가 근거에 있는지, evidence_quote가 근거에 글자 그대로 있는지
#   ② LLM 검사: 과장·잘못된 해석·근거 없는 주장
#   실패 → 이유를 붙여 다시 쓰기 (최대 MAX_REWRITES회) → 그래도 실패하면 건너뜀
# ══════════════════════════════════════════════════════════════════════════
MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], 1)}
MONTHS.update({m[:3]: i for m, i in list(MONTHS.items())})
_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
         "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen",
         "eighteen", "nineteen"]
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
         "eighty": 80, "ninety": 90}
NUMBER_WORDS = {w: i for i, w in enumerate(_ONES)}
NUMBER_WORDS.update(_TENS)
NUMBER_WORDS.update({"하나": 1, "둘": 2, "셋": 3, "넷": 4, "다섯": 5})
# "Twenty-four participants"처럼 합성어로 쓴 숫자 (1차 실행에서 24를 못 찾아 맞는 요약을 버림)
_COMPOUND_RE = re.compile(rf"\b({'|'.join(_TENS)})[-\s]({'|'.join(_ONES[1:10])})\b")


def numbers_in(text: str) -> set[str]:
    return {n.replace(",", "").lstrip("0") or "0"
            for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}


def evidence_numbers(item: dict) -> set[str]:
    ev = item["evidence"]
    nums = numbers_in(ev + " " + item["title"])
    low = ev.lower()
    for word, n in {**MONTHS, **NUMBER_WORDS}.items():
        if re.search(rf"\b{word}\b", low) or (word in ("하나", "둘", "셋", "넷", "다섯") and word in ev):
            nums.add(str(n))
    for tens, ones in _COMPOUND_RE.findall(low):
        nums.add(str(_TENS[tens] + _ONES.index(ones)))
    if item.get("published"):  # 발행 연도·월·일은 근거로 인정
        d = datetime.fromisoformat(item["published"])
        nums |= {str(d.year), str(d.month), str(d.day)}
    nums |= {str(now_kst().year)}
    return nums


def squash(s: str) -> str:
    s = s.lower().replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", s).strip()


def code_check(item: dict) -> list[str]:
    d = item["draft"]
    problems = []
    for field in ("headline", "summary", "insight", "key_facts"):
        if not d.get(field):
            problems.append(f"'{field}' 칸이 비어 있음")
    allowed = evidence_numbers(item)
    text = " ".join([d.get("headline", ""), d.get("summary", ""), d.get("insight", "")]
                    + [f.get("value", "") for f in d.get("key_facts", [])])
    missing = sorted(n for n in numbers_in(text) if n not in allowed)
    if missing:
        problems.append(f"근거 자료에 없는 숫자: {', '.join(missing)}")
    for f in d.get("key_facts", []):  # 독자가 읽는 값은 한국어여야 함 (영어 원문을 그대로 옮겨 오는 경우가 있었음)
        v = f.get("value", "")
        if len(v) > 20 and not re.search(r"[가-힣]", v) and not is_official_training(item):
            problems.append(f"'{f.get('label')}' 값이 한국어가 아님(원문 복사): \"{v[:40]}\"")
    ev = squash(item["evidence"])
    for f in d.get("key_facts", []):
        raw = f.get("evidence_quote", "")
        # 떨어진 구절을 "..."로 이어 붙인 인용도 있음 → 조각마다 원문에 있는지 확인
        # (실행 기록: 조각은 모두 원문에 있었는데 통째로 비교해서 맞는 요약을 3번 떨어뜨림)
        pieces = [squash(p).strip(" .,;") for p in re.split(r"\.\.\.|…", raw)]
        pieces = [p for p in pieces if p]
        # 공백 차이는 무시 (PubMed 원문에 "pNN50 b y 7.25%" 같은 띄어쓰기 오타가 있어 모델이 고쳐 옮기면 불일치가 났음)
        ev_ns = re.sub(r"\s+", "", ev)
        missing_piece = next((p for p in pieces if re.sub(r"\s+", "", p) not in ev_ns), None)
        if not pieces:
            problems.append(f"'{f.get('label')}'의 근거 구절이 비어 있음")
        elif missing_piece:
            problems.append(f"'{f.get('label')}'의 근거 구절 중 이 부분이 원문에 글자 그대로 없음: \"{missing_piece[:80]}\"")
    return problems


# LLM에게 '통과/실패' 한마디만 받으면 놓치는 게 많았다(1차 실행: '견봉하'를 '쇄골하'로 오역한 요약이 통과).
# 그래서 점검 항목을 하나씩 채우게 하고, 통과 여부는 코드가 그 답으로 정한다.
JUDGE_SYSTEM = """너는 뉴스레터 사실 검수자다. '근거 자료'(영어일 수 있음)와 한국어 '요약'(headline, summary, insight, key_facts 전부)을 대조한다.
번역·의역·요약 자체는 정상이다. 운동 동작 이름을 영어 원문 그대로 둔 것도 정상이다.
insight에서 동작 이름의 뜻을 풀어 쓴 것(예: legless rope climb = 다리를 쓰지 않고 로프 오르기)은 용어 설명이지 새 사실이 아니다.
아래 항목을 빠짐없이 채워라.

1. terms: 요약에 나온 의학·해부학·운동·대회 용어를 모두 적고, 근거 자료의 원어와 짝지어 뜻이 맞는지 판단한다.
   해부학 용어는 특히 주의(예: subacromial=견봉하, 쇄골하(subclavian)와 다름 / rotator cuff=회전근개).
2. claims: summary와 key_facts의 사실 문장을 하나씩 적고, 근거 자료에 뒷받침되는 원문 구절이 있는지 판단한다.
3. study: 근거가 연구(논문)일 때만 채운다. 아니면 null.
   - population: 근거 자료에 적힌 연구 대상
   - control_group: 처치 없는 대조군이 있는가 (두 운동법만 비교했다면 false)
   - summary_generalizes: 연구 대상과 조건이 다른 독자에게 결과를 '확정된 사실'로 단정하는가.
     연구 대상을 밝히고 "비슷한 증상이 있다면", "~일 수 있다"처럼 조건을 붙인 조언은 false다.
     연구 대상이 이미 크로스핏 참여자라면, 같은 조건(예: 어깨 통증이 있는 사람)으로 한정한 조언은 false다.
   - overclaims_effect: 대조군이 없는데 '효과가 있다/도움이 된다/개선된다'처럼 처치 효과로 단정하는가
4. insight_new_fact: insight가 근거 자료에 없는 사실을 새로 주장하는가

JSON으로만 답하라:
{
  "terms": [{"summary_term": "요약의 용어", "source_term": "근거의 원어", "correct": true/false, "note": "틀리면 바른 용어"}],
  "claims": [{"claim": "요약 속 사실 문장", "supported": true/false, "source_quote": "뒷받침하는 원문 구절 또는 빈 문자열"}],
  "study": {"population": "...", "control_group": true/false, "summary_generalizes": true/false, "overclaims_effect": true/false} 또는 null,
  "insight_new_fact": {"found": true/false, "detail": "..."}
}"""


def llm_check(item: dict) -> list[str]:
    user = (f"[근거 자료]\n{item['evidence']}\n\n[요약]\n"
            f"{json.dumps(item['draft'], ensure_ascii=False, indent=1)}")
    r = llm_json(JUDGE_SYSTEM, user, temperature=0)
    item["judge_detail"] = r  # 항목별 판단을 실행 기록에 남김
    problems = []
    for t in r.get("terms") or []:
        if t.get("correct") is False:
            problems.append(f"용어 오역: '{t.get('summary_term')}' (원어 {t.get('source_term')}) → {t.get('note', '')}")
    for c in r.get("claims") or []:
        if c.get("supported") is False:
            problems.append(f"근거 없는 내용: {c.get('claim')}")
    st = r.get("study")
    if isinstance(st, dict):
        if st.get("summary_generalizes"):
            problems.append(f"대상 일반화: 연구 대상은 '{st.get('population')}'인데 일반 회원에게 그대로 적용함")
        if st.get("overclaims_effect") and st.get("control_group") is False:
            problems.append("설계 과장: 대조군 없는 비교 연구를 효과가 있다고 단정함")
    nf = r.get("insight_new_fact") or {}
    if nf.get("found"):
        problems.append(f"insight에 근거 없는 사실: {nf.get('detail', '')}")
    return problems


def review_node(state: State) -> State:
    print(f"\n[4/5] 자동 검수 (라운드 {state['round']})")
    log = state.get("review_log", [])
    for item in state["picked"]:
        if item["status"] not in ("pending", "rewrite") or "draft" not in item:
            continue
        code_problems = code_check(item)
        llm_error = None
        try:
            llm_problems = llm_check(item)
        except Exception as e:  # 검수 API 자체가 실패 → 내용 문제가 아니므로 다시 써도 소용없음
            llm_problems, llm_error = [], f"LLM 검수 호출 실패: {e}"
        problems = code_problems + llm_problems
        if llm_error:
            # 검수하지 못한 요약은 내보내지 않는다(검수 안 된 정보 발행 방지). 실행은 계속
            item["status"], item["problems"] = "skipped", problems + [llm_error]
            outcome = "검수 불가(API 오류) → 건너뜀"
        elif not problems:
            item["status"], item["problems"] = "pass", []
            outcome = "통과"
        elif item["attempts"] <= MAX_REWRITES:
            item["status"], item["problems"] = "rewrite", problems
            outcome = f"실패 → 다시 쓰기 ({item['attempts']}/{MAX_REWRITES + 1}번째 시도였음)"
        else:
            item["status"], item["problems"] = "skipped", problems
            outcome = f"실패 → 최대 {MAX_REWRITES}회 재작성 초과, 건너뜀"
        log.append({"round": state["round"], "id": item["id"],
                    "headline": item["draft"].get("headline"), "attempt": item["attempts"],
                    "injected_error": bool(item.pop("injected_error", False)),
                    "code_problems": code_problems, "llm_problems": llm_problems,
                    "llm_error": llm_error, "outcome": outcome, "draft": item["draft"],
                    "judge_detail": item.pop("judge_detail", None)})
        print(f"  - {item['draft'].get('headline', '')[:40]}: {outcome}")
        for p in item["problems"]:
            print(f"      · {p}")
    return {"picked": state["picked"], "review_log": log}


def after_review(state: State) -> str:
    """다시 쓸 요약이 있으면 summarize로 되돌아가고, 없으면 발행으로."""
    if any(p["status"] == "rewrite" for p in state["picked"]):
        return "summarize"
    return "publish"


# ══════════════════════════════════════════════════════════════════════════
# 5단계. 발행 — Discord 웹훅
#   검수를 통과한 소식만 보낸다. 통과한 소식이 하나도 없는 날에는
#   '오늘은 새 소식이 없다'는 짧은 안내를 보내 에이전트가 돌았다는 것을 독자가 알게 한다.
# ══════════════════════════════════════════════════════════════════════════
DISCORD_DESC_MAX = 1500        # embed 설명 한 개 상한
DISCORD_MESSAGE_EMBED_MAX = 5500  # Discord는 한 메시지 embed 글자 합계 6,000자 제한 → 여유를 둠


def _embed_size(e: dict) -> int:
    return len(e["title"]) + len(e["description"]) + len(e["footer"]["text"])


def build_discord_messages(passed: list[dict]) -> list[tuple[dict, list[str]]]:
    """보낼 메시지 목록을 만든다. 각 항목은 (payload, 그 메시지에 담긴 URL 목록).
    embed 글자 합계가 6,000자를 넘으면 Discord가 메시지 전체를 거부(400)하므로 나눠 보낸다."""
    today = now_kst()
    weekday = "월화수목금토일"[today.weekday()]
    header = f"🏋️ **오늘의 크로스핏 브리핑** · {today.month}월 {today.day}일 ({weekday})"
    base = {"username": "크로스핏 브리핑"}
    if not passed:
        return [({**base, "content": header +
                  "\n오늘은 검수를 통과한 새 소식이 없어요. 내일 아침에 다시 찾아올게요! 💪"}, [])]
    embeds = []
    for p in passed:
        d = p["draft"]
        facts = "\n".join(f"• **{f['label']}**: {f['value']}" for f in d.get("key_facts", []))
        label = INSIGHT_LABEL.get(p["category"], "💡 핵심 포인트")
        desc = f"{d['summary']}\n\n**{label}**\n{d['insight']}"
        if facts:
            desc += f"\n\n📌 **핵심 정보**\n{facts}"
        if len(desc) > DISCORD_DESC_MAX:
            desc = desc[:DISCORD_DESC_MAX - 1] + "…"
        embeds.append(({
            "title": f"[{p['category']}] {d['headline']}"[:256], "url": p["url"],
            "description": desc, "color": CATEGORY_COLOR.get(p["category"], 0x95A5A6),
            "footer": {"text": f"출처: {p['source']} · 근거: {p['evidence_source']}"[:200]},
        }, p["url"]))

    messages, cur, cur_urls, size = [], [], [], 0
    for e, url in embeds:
        if cur and (size + _embed_size(e) > DISCORD_MESSAGE_EMBED_MAX or len(cur) == 10):
            messages.append(({**base, "embeds": cur}, cur_urls))
            cur, cur_urls, size = [], [], 0
        cur.append(e)
        cur_urls.append(url)
        size += _embed_size(e)
    messages.append(({**base, "embeds": cur}, cur_urls))
    messages[0][0]["content"] = (header + f"\n오늘 고른 소식 {len(passed)}건 · "
                                 "모든 요약은 원문 근거와 자동 대조했어요.")
    return messages


def post_discord(hook: str, payload: dict) -> requests.Response:
    r = requests.post(hook, json=payload, timeout=20)
    if r.status_code == 429:  # 속도 제한이면 알려 준 시간만큼 기다렸다 한 번 더
        time.sleep(float(r.json().get("retry_after", 2)))
        r = requests.post(hook, json=payload, timeout=20)
    return r


def publish_node(state: State) -> State:
    print("\n[5/5] 발행")
    passed = [p for p in state["picked"] if p["status"] == "pass"]
    skipped = [p for p in state["picked"] if p["status"] == "skipped"]
    print(f"  검수 통과 {len(passed)}건, 건너뜀 {len(skipped)}건")
    messages = build_discord_messages(passed)
    result = {"passed": len(passed), "skipped": len(skipped), "sent": False,
              "messages": len(messages), "responses": []}

    if state.get("options", {}).get("dry_run"):
        print(f"  (dry-run) Discord로 보낼 메시지 {len(messages)}개:\n")
        for payload, _ in messages:
            if payload.get("content"):
                print(payload["content"])
            for e in payload.get("embeds", []):
                print(f"\n  ■ {e['title']}\n    {e['url']}\n    " + e["description"].replace("\n", "\n    "))
        result["dry_run"] = True
    else:
        hook = os.getenv("DISCORD_WEBHOOK_URL")
        if not hook:
            result["error"] = "DISCORD_WEBHOOK_URL 없음"
            print("  ! DISCORD_WEBHOOK_URL이 없어 발행하지 못함")
        else:
            sent_urls = set()
            for payload, urls in messages:
                try:
                    r = post_discord(hook, payload)
                    ok = r.status_code in (200, 204)
                    result["responses"].append(r.status_code)
                    print(f"  Discord 응답: {r.status_code} {'성공' if ok else r.text[:200]}")
                except Exception as e:  # 네트워크 오류여도 실행 기록은 남기고 끝낸다
                    ok = False
                    result["responses"].append(str(e)[:100])
                    print(f"  Discord 전송 실패: {e}")
                if ok:
                    sent_urls |= set(urls)
            result["sent"] = len(result["responses"]) > 0 and all(
                s in (200, 204) for s in result["responses"])
            if sent_urls:  # 실제로 보낸 소식만 발송 기록에 남김 (못 보낸 건 다음 날 다시 후보)
                hist = load_history() | sent_urls
                HISTORY_FILE.write_text(json.dumps(sorted(hist), ensure_ascii=False, indent=1),
                                        encoding="utf-8")
    result["payloads"] = [m[0] for m in messages]
    return {"publish_result": result}


# ──────────────────────────────────────────────────────────────────────────
# 그래프 조립과 실행
# ──────────────────────────────────────────────────────────────────────────
def build_graph():
    from langgraph.graph import END, START, StateGraph
    g = StateGraph(State)
    g.add_node("collect", collect_node)
    g.add_node("select", select_node)
    g.add_node("summarize", summarize_node)
    g.add_node("review", review_node)
    g.add_node("publish", publish_node)
    g.add_edge(START, "collect")
    g.add_edge("collect", "select")
    g.add_edge("select", "summarize")
    g.add_edge("summarize", "review")
    g.add_conditional_edges("review", after_review, {"summarize": "summarize", "publish": "publish"})
    g.add_edge("publish", END)
    return g.compile()


def save_run_log(state: dict) -> Path:
    LOG_DIR.mkdir(exist_ok=True)
    path = LOG_DIR / f"run_{now_kst():%Y%m%d_%H%M%S}.json"
    picked = [{k: v for k, v in p.items() if k not in ("evidence",)} for p in state.get("picked", [])]
    data = {
        "run_at": now_kst().isoformat(),
        "options": state.get("options"),
        "selection_criteria": SELECTION_CRITERIA,
        "collect_log": state.get("collect_log"),
        "selection": state.get("scored"),
        "picked": picked,
        "review_log": state.get("review_log"),
        "publish_result": state.get("publish_result"),
    }
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return path


def main():
    ap = argparse.ArgumentParser(description="크로스핏 뉴스레터 에이전트")
    ap.add_argument("--dry-run", action="store_true", help="Discord 대신 화면에 출력")
    ap.add_argument("--collect-only", action="store_true", help="수집 단계만 실행")
    ap.add_argument("--inject-error", action="store_true", help="검수 테스트용 오류 주입")
    args = ap.parse_args()
    options = {"dry_run": args.dry_run, "inject_error": args.inject_error}

    if args.collect_only:
        out = collect_node({"options": options})
        for a in out["articles"]:
            print(f"  {a['id']} [{a['source']}] {a['title'][:70]}  (요약 {len(a['summary'])}자)")
        return

    if not os.getenv("OPENAI_API_KEY"):
        sys.exit("OPENAI_API_KEY가 없습니다. .env.example을 .env로 복사해 키를 넣어 주세요.")

    graph = build_graph()
    final = graph.invoke({"options": options}, {"recursion_limit": 25})
    path = save_run_log(final)
    print(f"\n실행 기록 저장: {path.relative_to(BASE_DIR)}")


if __name__ == "__main__":
    main()
