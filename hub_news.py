"""Channel Hub: automatic crypto news posts (RSS + public Telegram channels -> Gemini Bengali headline -> channel).

Pipeline: fetch -> freshness filter -> duplicate checks (link hash, English-title overlap, headline similarity)
-> Gemini headline/sentiment/emoji -> picture (source image, else AI image, else text only) -> post.
NEUTRAL posts are tracked and deleted again after an hour.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import random
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import parse_qsl, quote as url_quote, urlencode, urlsplit, urlunsplit

import aiohttp
import feedparser
from bs4 import BeautifulSoup
from PIL import Image, ImageOps

from hub_core import BD_TZ, HUB, Channel, ChannelLost, Footer, GeminiUnavailable, esc, in_window, parse_hhmm

log = logging.getLogger("crypto_analyst.hub.news")

# ---------------------------------------------------------------- configuration
RSS_FEEDS = (
    "https://cointelegraph.com/rss",
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://decrypt.co/feed",
    "https://www.theblock.co/rss.xml",
    "https://beincrypto.com/feed/",
    "https://www.newsbtc.com/feed/",
    "https://cryptoslate.com/feed/",
    "https://bitcoinmagazine.com/feed",
    "https://u.today/rss",
    "https://cryptobriefing.com/feed/",
    "https://news.google.com/rss/search?q=Trump+crypto&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=bitcoin+ETF&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=crypto+liquidation&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=cryptocurrency+regulation&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=crypto+market+Federal+Reserve&hl=en-US&gl=US&ceid=US:en",
)
TELEGRAM_CHANNELS = ("WatcherGuru", "cointelegraph", "tier10k", "WuBlockchain", "whale_alert_io", "CoindeskGlobal",
                     "the_block_crypto", "decryptnews", "cryptoboten")
TELEGRAM_PREVIEW_BASE = "https://t.me/s/"
TELEGRAM_MAX_POSTS_PER_CHANNEL = 8
FETCH_TIMEOUT = 12
FRESH_WINDOW_SECONDS = 300            # nothing older than 5 minutes is posted
SIMILARITY_THRESHOLD = 0.70
SIMILARITY_WINDOW = 100
MAX_ITEMS_PER_CYCLE = 15
POST_NEUTRAL = True
NATURAL_DELETE_AFTER_SECONDS = 3600
NATURAL_DELETE_MAX_ATTEMPTS = 3
HEADLINE_MIN_CHARS, HEADLINE_MAX_CHARS = 100, 150
ENABLE_AI_IMAGE = True
POLLINATIONS_BASE = "https://image.pollinations.ai/prompt"
POLLINATIONS_PARAMS = "width=1024&height=1024&nologo=true&nofeed=true&model=flux"
POLLINATIONS_WATERMARK_CROP_PX = 45
NEWS_IMAGE_WIDTH, NEWS_IMAGE_HEIGHT = 1280, 960     # every news picture is exactly 4:3
AI_DELAY = (3.0, 5.0)                 # random pause before each Gemini call (rate limits)
POST_DELAY = 5.0                      # pause between two posts (Telegram flood control)
RETRY_SLEEP = (2.0, 4.0)

SENTIMENT_EMOJI = {"BULLISH": "\U0001F7E2", "BEARISH": "\U0001F534", "NEUTRAL": "⚪"}
HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36 CryptoBarta/1.0",
                "Accept-Language": "bn,en;q=0.8"}


# ---------------------------------------------------------------- data model
def normalize_link(link: str) -> str:
    """Strip tracking parameters/fragment/www so the same article always hashes the same."""
    try:
        p = urlsplit(link.strip())
        if not p.netloc: return link.strip()
        host = p.netloc.lower().removeprefix("www.")
        keep = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                if not k.lower().startswith("utm_") and k.lower() not in ("fbclid", "gclid", "ref", "cmp", "sharer")]
        return urlunsplit((p.scheme.lower(), host, p.path.rstrip("/"), urlencode(keep), ""))
    except Exception:  # noqa: BLE001
        return link.strip()


@dataclass
class NewsItem:
    source_name: str
    source_type: str                  # "rss" | "telegram"
    title: str
    summary: str
    link: str
    images: list[str] = field(default_factory=list)
    published: datetime | None = None

    @property
    def link_hash(self) -> str:
        return hashlib.sha256(normalize_link(self.link).encode("utf-8")).hexdigest()


def netloc(url: str) -> str:
    m = re.match(r"https?://([^/]+)", url)
    return m.group(1).replace("www.", "") if m else url


def clean_html_to_text(raw: str, limit: int = 1200) -> str:
    if not raw: return ""
    try: text = BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)
    except Exception: text = re.sub(r"<[^>]+>", " ", raw)  # noqa: BLE001
    return re.sub(r"\s+", " ", text).strip()[:limit]


def entry_published(entry: Any) -> datetime:
    for key in ("published_parsed", "updated_parsed"):
        parsed = entry.get(key)
        if parsed:
            try: return datetime(*parsed[:6], tzinfo=timezone.utc)
            except Exception: continue  # noqa: BLE001
    return datetime.now(timezone.utc)


def entry_images(entry: Any) -> list[str]:
    urls: list[str] = []
    def add(u: Any) -> None:
        if u and isinstance(u, str) and u.startswith("http") and u not in urls: urls.append(u)
    for key in ("media_thumbnail", "media_content"):
        for m in entry.get(key, []) or []:
            if isinstance(m, dict): add(m.get("url"))
    for enc in entry.get("enclosures", []) or []:
        if isinstance(enc, dict) and str(enc.get("type", "")).startswith("image"): add(enc.get("href") or enc.get("url"))
    for m in re.finditer(r'<img[^>]+src=["\']([^"\']+)["\']', entry.get("summary", "") or "", re.I): add(m.group(1))
    return urls


def parse_rss(content: bytes, feed_url: str) -> list[NewsItem]:
    """Pure parser (no network): one feed's bytes -> NewsItems."""
    items: list[NewsItem] = []
    parsed = feedparser.parse(content)
    source = netloc(feed_url)
    for entry in parsed.entries[:30]:
        try:
            title = (entry.get("title") or "").strip()
            link = (entry.get("link") or "").strip()
            if not title or not link: continue
            items.append(NewsItem(source, "rss", title, clean_html_to_text(entry.get("summary", "")), link,
                                  entry_images(entry), entry_published(entry)))
        except Exception as exc:  # noqa: BLE001 - one bad entry must not drop the whole feed
            log.warning("RSS entry parse failed (%s): %s", feed_url, exc)
    return items


def parse_channel_html(page: str, channel: str, limit: int = TELEGRAM_MAX_POSTS_PER_CHANNEL) -> list[NewsItem]:
    """Pure parser for https://t.me/s/<channel>. Telegram may change this markup: if posts stop appearing,
    these CSS selectors are what to update."""
    items: list[NewsItem] = []
    soup = BeautifulSoup(page, "html.parser")
    for block in soup.select("div.tgme_widget_message")[-limit:]:
        text_el = block.select_one(".tgme_widget_message_text")
        if text_el is None: continue
        text = text_el.get_text(" ", strip=True)
        if not text: continue
        data_post = block.get("data-post")
        link = f"https://t.me/{data_post}" if data_post else f"{TELEGRAM_PREVIEW_BASE}{channel}"
        images: list[str] = []
        wrap = block.select_one(".tgme_widget_message_photo_wrap")
        if wrap is not None:
            m = re.search(r"background-image:\s*url\(['\"]?(.*?)['\"]?\)", wrap.get("style") or "")
            if m: images.append(m.group(1))
        published = datetime.now(timezone.utc)
        time_el = block.select_one("time[datetime]")
        if time_el is not None:
            try:
                published = datetime.fromisoformat(time_el.get("datetime").replace("Z", "+00:00"))
                if published.tzinfo is None: published = published.replace(tzinfo=timezone.utc)
            except Exception: pass  # noqa: BLE001
        items.append(NewsItem(channel, "telegram", text[:300], text[:1500], link, images, published))
    return items


# ---------------------------------------------------------------- fetching
async def _get(session: aiohttp.ClientSession, url: str, *, timeout: float = FETCH_TIMEOUT) -> bytes:
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
        resp.raise_for_status()
        return await resp.read()


async def resolve_google_news_url(session: aiohttp.ClientSession, gn_link: str) -> str | None:
    """Google News redirect link -> the publisher's real URL (best effort; None keeps the original link)."""
    try:
        page = (await _get(session, gn_link, timeout=10)).decode("utf-8", "ignore")
        sg, ts = re.search(r'data-n-a-sg="([^"]+)"', page), re.search(r'data-n-a-ts="([^"]+)"', page)
        m_id = re.search(r"/articles/([A-Za-z0-9_\-]+)", gn_link)
        if not (sg and ts and m_id): return None
        inner = json.dumps(["garturlreq", [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None, None, None, 0, 1],
                                           "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0], m_id.group(1), int(ts.group(1)), sg.group(1)])
        async with session.post("https://news.google.com/_/DotsSplashUi/data/batchexecute",
                                data={"f.req": json.dumps([[["Fbv4je", inner, None, "generic"]]])},
                                headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
                                timeout=aiohttp.ClientTimeout(total=10)) as resp:
            resp.raise_for_status()
            body = await resp.text()
        m = re.search(r'garturlres\\+",\\+"(.*?)\\+",1', body, re.S)
        if not m: return None
        raw = m.group(1).replace('\\"', '"').replace("\\\\", "\\")
        raw = re.sub(r"\\u([0-9a-fA-F]{4})", lambda x: chr(int(x.group(1), 16)), raw)
        return raw if raw.startswith("http") and "news.google.com" not in raw else None
    except Exception as exc:  # noqa: BLE001
        log.debug("Google News link decode failed: %s", exc)
        return None


async def _fetch_feed(session: aiohttp.ClientSession, url: str) -> list[NewsItem]:
    try:
        content = await _get(session, url)
        return await asyncio.to_thread(parse_rss, content, url)
    except Exception as exc:  # noqa: BLE001 - one dead feed is normal
        log.warning("RSS fetch failed (%s): %s", url, exc)
        return []


async def _fetch_channel(session: aiohttp.ClientSession, channel: str) -> list[NewsItem]:
    try:
        content = await _get(session, f"{TELEGRAM_PREVIEW_BASE}{channel}")
        return await asyncio.to_thread(parse_channel_html, content.decode("utf-8", "ignore"), channel)
    except Exception as exc:  # noqa: BLE001
        log.warning("Telegram channel fetch failed (%s): %s", channel, exc)
        return []


async def fetch_all(session: aiohttp.ClientSession) -> list[NewsItem]:
    gate = asyncio.Semaphore(6)
    async def limited(coro: Any) -> list[NewsItem]:
        async with gate: return await coro
    results = await asyncio.gather(*(limited(_fetch_feed(session, u)) for u in RSS_FEEDS),
                                   *(limited(_fetch_channel(session, c)) for c in TELEGRAM_CHANNELS))
    items = [it for chunk in results for it in chunk]
    log.info("Hub news: %d items from %d feeds + %d channels", len(items), len(RSS_FEEDS), len(TELEGRAM_CHANNELS))
    return items


def is_fresh(item: NewsItem, floor: datetime, now: datetime | None = None) -> bool:
    """Published within the freshness window AND after ``floor`` (start-up / channel activation), so a restart or a
    newly connected channel never receives a backlog."""
    if item.published is None: return False
    now = now or datetime.now(timezone.utc)
    published = item.published if item.published.tzinfo else item.published.replace(tzinfo=timezone.utc)
    return published >= max(floor, now - timedelta(seconds=FRESH_WINDOW_SECONDS))


# ---------------------------------------------------------------- duplicate detection
_STOPWORDS = {"the", "and", "for", "with", "from", "that", "this", "after", "before", "over", "into", "will", "are", "was", "were",
              "has", "have", "its", "but", "not", "you", "your", "his", "her", "their", "our", "who", "what", "when", "why", "how",
              "than", "then", "them", "they", "she", "him", "been", "being", "more", "most", "some", "such", "only", "also", "can",
              "may", "could", "would", "should", "about", "above", "below", "between", "during", "under", "again", "there", "here",
              "each", "other", "while", "both", "few", "many", "much", "any", "all", "one", "two", "three", "top", "new", "amid",
              "per", "vs", "now", "says", "said"}


def title_tokens(title: str) -> set[str]:
    """Comparable tokens of an English title. Numbers stay whole (66,000 and 67,000 are different events)."""
    text = (title or "").lower()
    numbers = {n.replace(",", "").replace(".", "") for n in re.findall(r"\d[\d,\.]*\d|\d", text)}
    tokens: set[str] = set()
    for t in re.findall(r"[a-z]+", re.sub(r"\d[\d,\.]*", " ", text)):
        if len(t) > 3 and t.endswith("s"): t = t[:-1]
        if t in _STOPWORDS or len(t) < 3: continue
        tokens.add(t)
    return tokens | {n for n in numbers if len(n) >= 2}


def title_is_duplicate(title: str, stored_titles: list[str], threshold: float = SIMILARITY_THRESHOLD) -> bool:
    cand = title_tokens(title)
    if len(cand) < 5: return False                      # too little information to judge
    cand_digits = {t for t in cand if t.isdigit() and len(t) >= 3}
    for stored_title in stored_titles:
        stored = title_tokens(stored_title)
        if not stored or len(cand & stored) < len(cand) * threshold: continue
        stored_digits = {t for t in stored if t.isdigit() and len(t) >= 3}
        if cand_digits and stored_digits and cand_digits.isdisjoint(stored_digits): continue   # different figures, different event
        return True
    return False


def normalize_headline(text: str) -> str:
    return re.sub(r"[^\wঀ-৿]+", " ", (text or "").lower(), flags=re.UNICODE).strip()


def _cosine(a: Counter, b: Counter) -> float:
    dot = sum(a[k] * b[k] for k in a.keys() & b.keys())
    na, nb = sum(v * v for v in a.values()) ** 0.5, sum(v * v for v in b.values()) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def headline_is_similar(headline: str, stored_headlines: list[str], threshold: float = SIMILARITY_THRESHOLD) -> bool:
    cand = normalize_headline(headline)
    if not cand: return False
    cand_words = Counter(cand.split())
    for stored in stored_headlines:
        norm = normalize_headline(stored)
        if not norm: continue
        if SequenceMatcher(None, cand, norm).ratio() >= threshold: return True
        if _cosine(cand_words, Counter(norm.split())) >= threshold: return True
    return False


async def link_processed(store: Any, link_hash: str) -> bool:
    return await store.fetchval("SELECT 1 FROM hub_posted_items WHERE link_hash=$1", link_hash) is not None


async def record_item(store: Any, item: NewsItem, headline: str, posted: bool) -> None:
    try:
        await store.execute("INSERT INTO hub_posted_items(link_hash,link,headline_bn,source,posted,title_orig) VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT DO NOTHING",
                            item.link_hash, item.link, headline[:300], item.source_name, posted, (item.title or "")[:300])
    except Exception as exc:  # noqa: BLE001
        log.warning("Hub news record failed: %s", exc)


async def recent_posted(store: Any, column: str) -> list[str]:
    assert column in {"title_orig", "headline_bn"}
    rows = await store.fetch(f"SELECT {column} AS v FROM hub_posted_items WHERE posted AND COALESCE({column},'')<>'' ORDER BY id DESC LIMIT $1", SIMILARITY_WINDOW)
    return [r["v"] for r in rows]


# ---------------------------------------------------------------- Gemini headline
HEADLINE_PROMPT = """তুমি "CRYPTO BARTA" টেলিগ্রাম চ্যানেলের একজন অভিজ্ঞ ক্রিপ্টো নিউজ এডিটর।
নিচে একটি ক্রিপ্টো খবর দেওয়া আছে, সেটি থেকে বাংলা হেডলাইন লিখো।

সোর্স: {source}
খবরের শিরোনাম: {title}
খবরের বিবরণ: {summary}

নিয়ম (অবশ্যই মানতে হবে):
- এই খবরটি ছোট, রুটিন বা মাইনর হলেও অবশ্যই একটি হেডলাইন দাও। কোনো খবর বাদ দেবে না।
- headline_bn ঠিক {min_chars} থেকে {max_chars} অক্ষরের হবে (বাংলা) এবং খবরের মূল ঘটনা সংক্ষেপে বলবে। কোনো মতামত বা বাড়তি ব্যাখ্যা নয়।
- sentiment: বাজার বা খবরের প্রভাব অনুযায়ী শুধু একটি: "BULLISH", "BEARISH" বা "NEUTRAL"।
- emoji: খবরের বিষয়ের সাথে মানানসই একটি ইমোজি।

শুধু নিচের JSON ফরম্যাটে উত্তর দাও, কোনো অতিরিক্ত লেখা, মার্কডাউন বা কোড-ফেন্স নয়:
{{"sentiment": "BULLISH|BEARISH|NEUTRAL", "headline_bn": "...", "emoji": "..."}}
"""
REWRITE_NOTE = "\nআগের উত্তরের headline_bn অক্ষরসংখ্যা নিয়ম মেনেনি। আবার চেষ্টা করো: headline_bn কড়াভাবে {min_chars} থেকে {max_chars} অক্ষরের মধ্যে রাখো। শুধু JSON দাও।\n"


def parse_headline_json(raw: str) -> dict[str, str] | None:
    if not raw: return None
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    m = re.search(r"\{.*\}", text, re.S)
    if not m: return None
    try: data = json.loads(m.group(0))
    except Exception: return None  # noqa: BLE001
    if not isinstance(data, dict): return None
    headline = str(data.get("headline_bn", "")).strip()
    if not headline: return None
    sentiment = str(data.get("sentiment", "")).strip().upper()
    if sentiment not in SENTIMENT_EMOJI: sentiment = "NEUTRAL"
    emoji = str(data.get("emoji", "")).strip()
    if not emoji or len(emoji) > 8: emoji = SENTIMENT_EMOJI[sentiment]
    return {"sentiment": sentiment, "headline_bn": headline, "emoji": emoji}


async def make_headline(item: NewsItem) -> tuple[str, dict[str, str] | None]:
    """('ok', data) | ('format_failed', None) | raises GeminiUnavailable when no key/quota works."""
    base = HEADLINE_PROMPT.format(source=f"{item.source_name} ({item.source_type})", title=item.title[:400],
                                  summary=(item.summary or item.title)[:1200], min_chars=HEADLINE_MIN_CHARS, max_chars=HEADLINE_MAX_CHARS)
    rewrite = REWRITE_NOTE.format(min_chars=HEADLINE_MIN_CHARS, max_chars=HEADLINE_MAX_CHARS)
    assert HUB.gemini is not None
    for attempt in range(3):
        await asyncio.sleep(random.uniform(*AI_DELAY))
        parsed = parse_headline_json(await HUB.gemini.generate(base if attempt == 0 else base + "\n" + rewrite))
        if parsed is None: continue
        if HEADLINE_MIN_CHARS <= len(parsed["headline_bn"]) <= HEADLINE_MAX_CHARS: return "ok", parsed
        log.info("Headline length %d outside %d-%d, retrying", len(parsed["headline_bn"]), HEADLINE_MIN_CHARS, HEADLINE_MAX_CHARS)
    return "format_failed", None


# ---------------------------------------------------------------- pictures and caption
def fit_4_3(img: Image.Image) -> Image.Image:
    img = img.convert("RGB")
    w = img.size[0]
    tw = NEWS_IMAGE_WIDTH if w >= NEWS_IMAGE_WIDTH else max(8, (w // 4) * 4)
    return ImageOps.fit(img, (tw, tw * NEWS_IMAGE_HEIGHT // NEWS_IMAGE_WIDTH), Image.LANCZOS)


def prepare_source_image(data: bytes) -> bytes | None:
    """Validate a downloaded picture and return it as a 4:3 JPEG (None for icons/broken files)."""
    try:
        img = Image.open(io.BytesIO(data)); img.load()
        if min(img.size) < 200: return None
        out = io.BytesIO(); fit_4_3(img).save(out, format="JPEG", quality=88)
        return out.getvalue()
    except Exception: return None  # noqa: BLE001


def prepare_ai_image(data: bytes) -> bytes | None:
    try:
        img = Image.open(io.BytesIO(data)); img.load(); img = img.convert("RGB")
        w, h = img.size
        if w < 64 or h < 64: raise ValueError("too small")
        if h > POLLINATIONS_WATERMARK_CROP_PX + 64: img = img.crop((0, 0, w, h - POLLINATIONS_WATERMARK_CROP_PX))
        out = io.BytesIO(); fit_4_3(img).save(out, format="PNG")
        return out.getvalue()
    except Exception: return None  # noqa: BLE001


async def download_source_image(session: aiohttp.ClientSession, url: str) -> bytes | None:
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            resp.raise_for_status()
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype and not (ctype.startswith("image/") or ctype == "application/octet-stream"): return None
            data = await resp.read()
        return await asyncio.to_thread(prepare_source_image, data)
    except Exception as exc:  # noqa: BLE001
        log.debug("Source image failed (%s): %s", url, exc)
        return None


async def generate_ai_image(session: aiohttp.ClientSession, item: NewsItem, headline: str) -> bytes | None:
    if not ENABLE_AI_IMAGE: return None
    prompt = "professional cryptocurrency news editorial illustration, dark modern financial style, dramatic lighting, high detail, no text, no watermark: " + (item.title or headline)[:300]
    url = f"{POLLINATIONS_BASE}/{url_quote(prompt, safe='')}?{POLLINATIONS_PARAMS}"
    for attempt in range(3):
        if attempt: await asyncio.sleep(random.uniform(*RETRY_SLEEP))
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=120)) as resp:
                resp.raise_for_status(); data = await resp.read()
            ready = await asyncio.to_thread(prepare_ai_image, data)
            if ready: return ready
        except Exception as exc:  # noqa: BLE001
            log.warning("AI image attempt %d/3 failed: %s", attempt + 1, exc)
    return None


def build_caption(headline: str, sentiment: str, emoji: str, item: NewsItem, footer: Footer) -> str:
    lines = [f"{emoji} <b>{esc(headline)}</b>", "", f"📊 <b>MARKET HINT:</b> <b>{sentiment}</b> {SENTIMENT_EMOJI.get(sentiment, '⚪')}"]
    if item.source_type == "rss": lines += ["", f'🌐 <b>Source:</b> <a href="{esc(item.link)}">Click Here</a>']
    lines += ["", footer.html()]          # the "Follow: CRYPTO UPDATE" line under every post
    return "\n".join(lines)


async def post_item(ch: Channel, session: aiohttp.ClientSession, item: NewsItem, headline: str, sentiment: str, emoji: str, footer: Footer) -> int | None:
    caption = build_caption(headline, sentiment, emoji, item, footer)
    for url in dict.fromkeys(u for u in item.images if u and u.startswith("http")):
        data = await download_source_image(session, url)
        if data:
            mid = await ch.send_photo(data, caption, filename="source.jpg")
            if mid: return mid
        break                                           # only the first picture is tried
    ai = await generate_ai_image(session, item, headline)
    if ai:
        mid = await ch.send_photo(ai, caption, filename="ai_news.png")
        if mid: return mid
    return await ch.send_text(caption)


# ---------------------------------------------------------------- neutral auto-delete
async def track_natural(store: Any, message_id: int, link: str = "") -> None:
    await store.execute("INSERT INTO hub_natural_posts(message_id,posted_at,link) VALUES($1,$2,$3) ON CONFLICT(message_id) DO UPDATE SET posted_at=EXCLUDED.posted_at, deleted=FALSE, attempts=0",
                        int(message_id), time.time(), link or "")


async def delete_expired_natural(ch: Channel, store: Any, now: float | None = None) -> int:
    cutoff = (now if now is not None else time.time()) - NATURAL_DELETE_AFTER_SECONDS
    rows = await store.fetch("SELECT message_id, attempts FROM hub_natural_posts WHERE NOT deleted AND posted_at <= $1 ORDER BY posted_at LIMIT 50", cutoff)
    done = 0
    for row in rows:
        if await ch.delete(row["message_id"]):
            await store.execute("UPDATE hub_natural_posts SET deleted=TRUE WHERE message_id=$1", row["message_id"]); done += 1
            continue
        attempts = int(row["attempts"] or 0) + 1                       # already gone / no right: stop after a few tries
        await store.execute("UPDATE hub_natural_posts SET attempts=$2, deleted=$3 WHERE message_id=$1", row["message_id"], attempts, attempts >= NATURAL_DELETE_MAX_ATTEMPTS)
    return done


# ---------------------------------------------------------------- one item, one cycle
async def handle_item(ch: Channel, session: aiohttp.ClientSession, store: Any, item: NewsItem, footer: Footer) -> str:
    """Returns what happened: 'posted' | 'duplicate' | 'skipped' | 'failed'. Raises GeminiUnavailable / ChannelLost."""
    if title_is_duplicate(item.title, await recent_posted(store, "title_orig")):
        await record_item(store, item, item.title or "(duplicate)", False); return "duplicate"
    status, data = await make_headline(item)
    if status == "format_failed":
        await record_item(store, item, item.title or "(headline failed)", False); return "skipped"
    assert data is not None
    headline = data["headline_bn"]
    if data["sentiment"] == "NEUTRAL" and not POST_NEUTRAL:
        await record_item(store, item, headline, False); return "skipped"
    if headline_is_similar(headline, await recent_posted(store, "headline_bn")):
        await record_item(store, item, headline, False); return "duplicate"
    mid = await post_item(ch, session, item, headline, data["sentiment"], data["emoji"], footer)
    if not mid:
        log.warning("Hub news post failed, will retry while fresh: %s", item.link); return "failed"
    await record_item(store, item, headline, True)
    if data["sentiment"] == "NEUTRAL": await track_natural(store, mid, item.link)
    HUB.note_post("news")
    log.info("Hub news posted [%s]: %s", item.source_name, headline[:80])
    return "posted"


async def quiet_now(store: Any, now: datetime | None = None) -> bool:
    if await store.get("quiet_enabled") != "1": return False
    start, end = parse_hhmm(await store.get("quiet_start") or ""), parse_hhmm(await store.get("quiet_end") or "")
    if not start or not end: return False
    local = (now or datetime.now(timezone.utc)).astimezone(BD_TZ)
    return in_window(local.hour * 60 + local.minute, start, end)


_cycle_lock = asyncio.Lock()


async def run_news_cycle(items: list[NewsItem] | None = None) -> dict[str, int]:
    """One pass. ``items`` can be supplied (tests); otherwise everything is fetched."""
    stats = {"fetched": 0, "fresh": 0, "posted": 0, "duplicate": 0, "skipped": 0, "failed": 0}
    if _cycle_lock.locked(): return stats                           # previous pass still running
    async with _cycle_lock:
        store = await HUB.ensure_store()
        ch = await HUB.channel()
        if store is None or ch is None or await quiet_now(store): return stats
        activated = await store.get("channel_activated_at")
        try: floor = max(HUB.started_at, datetime.fromisoformat(activated)) if activated else HUB.started_at
        except ValueError: floor = HUB.started_at
        footer = await HUB.footer()
        async with aiohttp.ClientSession(headers=HTTP_HEADERS) as session:
            if items is None: items = await fetch_all(session)
            stats["fetched"] = len(items)
            fresh = sorted((it for it in items if is_fresh(it, floor)), key=lambda it: it.published or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
            stats["fresh"] = len(fresh)
            seen: set[str] = set(); processed = 0
            for item in fresh:
                if processed >= MAX_ITEMS_PER_CYCLE: break
                if item.link_hash in seen: continue
                seen.add(item.link_hash)
                if await link_processed(store, item.link_hash): continue
                if "news.google.com" in item.link:                  # resolve only what we may post: it costs two requests
                    real = await resolve_google_news_url(session, item.link)
                    if real:
                        item.link, item.source_name = real, netloc(real)
                        if item.link_hash in seen or await link_processed(store, item.link_hash): continue
                        seen.add(item.link_hash)
                processed += 1
                try:
                    outcome = await handle_item(ch, session, store, item, footer)
                except GeminiUnavailable as exc:
                    HUB.note_error("news", f"Gemini: {exc.kind}")
                    log.warning("Hub news stopped for this cycle: Gemini %s", exc.kind); break
                except ChannelLost as exc:
                    await HUB.mark_lost(str(exc)); break
                except Exception as exc:  # noqa: BLE001 - one bad item must not kill the cycle
                    log.exception("Hub news item failed (%s): %s", item.link, exc); stats["failed"] += 1; continue
                stats[outcome] += 1
                if outcome == "posted": await asyncio.sleep(POST_DELAY)
    return stats


async def news_housekeeping() -> None:
    """Delete expired NEUTRAL posts (every minute) and prune old history."""
    store, ch = await HUB.ensure_store(), await HUB.channel()
    if store is None or ch is None: return
    try: await delete_expired_natural(ch, store)
    except ChannelLost as exc: await HUB.mark_lost(str(exc))
