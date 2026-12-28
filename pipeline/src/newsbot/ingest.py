"""RSS 수집: 피드를 받아 제목, 설명, URL만 articles에 저장한다.

RSS 설명에 제목 말고는 내용이 없으면 기사 페이지의 meta description으로 채운다.
채울 수 없는 기사는 설명을 비워 저장하고, 이후 단계에서 쓰지 않는다.
"""

import html
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import feedparser
import httpx
import yaml

from . import config

log = logging.getLogger(__name__)

# 사건으로 볼 수 없는 공지성 기사
NOISE_TITLE = re.compile(r"^\s*[\[【(<]\s*(인사|부고|게시판|포토|사진|그래픽|표|알림|오늘의 날씨|날씨|운세|오늘의 운세|모멘트|영상)\s*[\]】)>]")
TAG = re.compile(r"<[^>]+>")
SPACE = re.compile(r"\s+")
# 일부 피드에 섞여 오는 일본어 번역판 기사(가나 문자)
FOREIGN_SCRIPT = re.compile(r"[\u3040-\u30ff]")
# RSS 설명은 피드가 주는 만큼 저장한다. 본문 전체를 넣는 피드도 있어 상한을 둔다.
DESCRIPTION_LIMIT = 1000
# 제목과 기자 이름 등을 빼고 이만큼은 남아야 설명으로 본다
MIN_DESCRIPTION = 20
# meta description 끝에 붙는 ", 홍길동 기자, 경제"
BYLINE = re.compile(r",[^,]{0,30}기자(\s*,[^,]{1,10})?\s*$")
# 비교를 방해하는 따옴표와 폭 없는 문자
IGNORED = re.compile("[\"'“”‘’\u200b-\u200d\ufeff]")
META = re.compile(r"<meta\b[^>]*>", re.I)
ATTR = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
# meta 태그는 <head>에 있으므로 여기까지만 받는다
PAGE_LIMIT = 300_000
USER_AGENT = {"User-Agent": "Mozilla/5.0 (newsbot)"}
# 너무 오래된 기사는 RSS에 남아 있어도 받지 않는다
MAX_AGE = timedelta(days=3)


def load_feeds() -> list[dict]:
    with open(config.FEEDS_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)["feeds"]


def clean(text: str | None, limit: int) -> str:
    text = SPACE.sub(" ", html.unescape(TAG.sub(" ", text or ""))).strip()
    return text[:limit]


def description(entry) -> str:
    """RSS 설명(summary). 비어 있으면 content로 대신한다(조선일보처럼 설명을 content에 넣는 피드)."""
    text = clean(entry.get("summary"), DESCRIPTION_LIMIT)
    if not text and entry.get("content"):
        text = clean(entry["content"][0].get("value"), DESCRIPTION_LIMIT)
    return text


def _bigrams(text: str) -> set[str]:
    text = re.sub(r"\W", "", text)
    return {text[i : i + 2] for i in range(len(text) - 1)}


def substance(title: str, text: str) -> str:
    """설명에서 제목 반복과 기자 표기를 뺀 나머지. 남는 내용이 없으면 빈 문자열."""
    text = SPACE.sub(" ", IGNORED.sub("", text)).strip()
    plain_title = SPACE.sub(" ", IGNORED.sub("", title)).strip()
    if text.startswith(plain_title):
        text = text[len(plain_title) :]
    text = BYLINE.sub("", text).strip(" ,·-|")
    return text[:DESCRIPTION_LIMIT] if len(text) >= MIN_DESCRIPTION else ""


def rewrites_title(title: str, text: str) -> bool:
    """제목을 조금 고쳐 다시 쓴 것. 한국어 meta description에만 쓴다(영어 설명은 제목과 글자가 많이 겹친다)."""
    grams = _bigrams(text)
    return len(grams & _bigrams(title)) > 0.6 * len(grams)


def meta_description(page: str) -> str:
    found = {}
    for tag in META.findall(page):
        attrs = {name.lower(): a or b for name, a, b in ATTR.findall(tag)}
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        if key in ("og:description", "description"):
            found[key] = clean(attrs.get("content"), DESCRIPTION_LIMIT * 2)
    return found.get("description") or found.get("og:description") or ""


def fill_description(item: dict) -> dict | None:
    """페이지에서 설명을 채운다. 페이지를 받지 못하면 None(저장하지 않고 다음 실행에서 다시 시도)."""
    try:
        with httpx.stream("GET", item["url"], timeout=10, follow_redirects=True, headers=USER_AGENT) as res:
            res.raise_for_status()
            body = b""
            for chunk in res.iter_bytes():
                body += chunk
                if b"</head>" in body or len(body) >= PAGE_LIMIT:
                    break
            page = body.decode(res.charset_encoding or "utf-8", errors="replace")
    except (httpx.HTTPError, httpx.InvalidURL, LookupError) as e:
        log.debug("기사 페이지 실패 %s: %s", item["url"], e)
        return None
    text = substance(item["title"], meta_description(page))
    if re.search("[가-힣]", text) and rewrites_title(item["title"], text):
        text = ""
    return {**item, "description": text}


def published_kst(entry) -> datetime | None:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    # feedparser는 struct_time을 UTC로 정규화해 준다
    return datetime(*parsed[:6], tzinfo=timezone.utc).astimezone(config.KST)


def fetch(feed: dict) -> list[dict]:
    try:
        res = httpx.get(feed["url"], timeout=20, follow_redirects=True, headers=USER_AGENT)
        res.raise_for_status()
    except httpx.HTTPError as e:
        log.warning("피드 실패 %s: %s", feed["url"], e)
        return []
    parsed = feedparser.parse(res.content)
    now = datetime.now(config.KST)
    items = []
    for entry in parsed.entries:
        url, title = entry.get("link"), clean(entry.get("title"), 300)
        published = published_kst(entry)
        if not url or not title or not published or NOISE_TITLE.search(title) or FOREIGN_SCRIPT.search(title):
            continue
        if published > now + timedelta(hours=1) or now - published > MAX_AGE:
            continue
        items.append({
            "url": url.strip(),
            "outlet": feed["outlet"],
            "lang": feed["lang"],
            "title": title,
            "description": description(entry),
            "category_hint": feed.get("category_hint"),
            "published_at": published.isoformat(timespec="seconds"),
            "date": published.date().isoformat(),
        })
    return items


def run(conn) -> int:
    feeds = load_feeds()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(fetch, feeds))
    known = {r[0] for r in conn.execute("SELECT url FROM articles")}
    new = list({item["url"]: item for items in results for item in items if item["url"] not in known}.values())
    ready = [item for item in new if substance(item["title"], item["description"])]
    thin = [item for item in new if not substance(item["title"], item["description"])]
    with ThreadPoolExecutor(max_workers=4) as pool:
        fetched = [item for item in pool.map(fill_description, thin) if item]
    inserted = 0
    for item in ready + fetched:
        cur = conn.execute(
            """INSERT OR IGNORE INTO articles
               (url, outlet, lang, title, description, category_hint, published_at, date)
               VALUES (:url, :outlet, :lang, :title, :description, :category_hint, :published_at, :date)""",
            item,
        )
        inserted += cur.rowcount
    conn.commit()
    filled = sum(bool(item["description"]) for item in fetched)
    log.info("수집: 피드 %d개, 새 기사 %d건", len(feeds), inserted)
    log.info(
        "설명 없는 기사 %d건: 페이지에서 채움 %d, 채우지 못해 제외 %d, 페이지 실패 %d",
        len(thin), filled, len(fetched) - filled, len(thin) - len(fetched),
    )
    return inserted
