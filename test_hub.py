"""Channel Hub tests.

Pure logic runs everywhere. The scenario tests need PostgreSQL: set HUB_TEST_DATABASE_URL (CI does) or they are skipped.
"""
import asyncio
import io
import re
import json
import os
import random
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import hub_cards
import hub_core
import hub_market
import hub_news
import hub_ui
from hub_core import HUB, Channel, ChannelLost, GeminiPool, GeminiUnavailable, classify_gemini_error, in_window, mask_key

DB_URL = os.getenv("HUB_TEST_DATABASE_URL", "")
needs_db = pytest.mark.skipif(not DB_URL, reason="HUB_TEST_DATABASE_URL not set")
NOW = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)


def run(coro): return asyncio.run(coro)


# ================================================================= pure logic
def test_parse_channel_ref():
    assert hub_ui.parse_channel_ref("@MyChannel") == "@MyChannel"
    assert hub_ui.parse_channel_ref("https://t.me/MyChannel") == "@MyChannel"
    assert hub_ui.parse_channel_ref("t.me/MyChannel/") == "@MyChannel"
    assert hub_ui.parse_channel_ref("MyChannel") == "@MyChannel"
    assert hub_ui.parse_channel_ref("-1001234567890") == -1001234567890
    assert hub_ui.parse_channel_ref("hi") is None
    assert hub_ui.parse_channel_ref("two words") is None


def test_parse_coin_line_flash_window_url_key():
    assert hub_ui.parse_coin_line("SOL 5") == ("SOL", 5.0, -8.0)
    assert hub_ui.parse_coin_line("solusdt 0.5 -9") == ("SOL", 0.5, -9.0)
    assert hub_ui.parse_coin_line("SOL ৫") == ("SOL", 5.0, -8.0)          # Bengali digits are accepted
    assert hub_ui.parse_coin_line("SOL 0") is None and hub_ui.parse_coin_line("SOL") is None
    assert hub_ui.parse_flash("-7") == -7.0 and hub_ui.parse_flash("7") == -7.0
    assert hub_ui.parse_flash("off") is None and hub_ui.parse_flash("abc") is False
    assert hub_ui.parse_window("23:00-06:00") == ("23:00", "06:00")
    assert hub_ui.parse_window("৯:৩০ - ১১:০০") == ("09:30", "11:00")
    assert hub_ui.parse_window("25:00-06:00") is None
    assert hub_ui.parse_url("https://t.me/x") and hub_ui.parse_url("t.me/x") is None
    assert hub_ui.looks_like_key("AIzaSyA" + "b" * 30) and not hub_ui.looks_like_key("hello world")
    assert hub_ui.looks_like_key("AQ.Ab8RN6K" + "x" * 30)                       # newer Gemini keys contain a dot


def test_mask_and_windows():
    assert mask_key("AIzaSyABCDEFGHIJKLMN1234") == "AIza…1234" and mask_key("short") == "••••"
    assert in_window(23 * 60 + 30, (23, 0), (6, 0)) and in_window(2 * 60, (23, 0), (6, 0))   # wraps midnight
    assert not in_window(12 * 60, (23, 0), (6, 0)) and in_window(9 * 60, (8, 0), (10, 0))
    assert not in_window(9 * 60, (8, 0), (8, 0))


def test_crossed_levels_and_formatting():
    assert hub_market.crossed_levels(79_900, 80_100, 500) == [(80_000.0, True)]
    assert hub_market.crossed_levels(80_100, 79_900, 500) == [(80_000.0, False)]
    assert hub_market.crossed_levels(79_000, 80_600, 500) == [(79_500.0, True), (80_000.0, True), (80_500.0, True)]   # a jump skips nothing
    assert hub_market.crossed_levels(80_100, 80_100, 500) == []
    assert hub_market.crossed_levels(80_300, 79_400, 500) == [(80_000.0, False), (79_500.0, False)]
    assert hub_market.fmt_level(80_000, 500) == "$80,000" and hub_market.fmt_level(2.55, 0.05) == "$2.55"
    cap = hub_market.milestone_caption("BTC/USDT", 80_000, 500, True, "https://t.me/x")
    assert cap == '📈 $80,000 <a href="https://t.me/x">@btc_price</a>'
    assert hub_market.milestone_caption("ETH/USDT", 2650, 50, False, "https://t.me/x").startswith("📉 $2,650 ")


def mk_headline(seed: int) -> str:
    words = ("বাজার দাম বিনিয়োগকারী ইটিএফ নিয়ন্ত্রণ আইন মাইনিং ওয়ালেট এক্সচেঞ্জ লেনদেন তহবিল প্রবাহ কোম্পানি সরকার ব্যাংক সুদ হার মুদ্রাস্ফীতি "
             "প্রযুক্তি নিরাপত্তা হ্যাক চুরি তদন্ত অনুমোদন প্রস্তাব ভোট পরিকল্পনা চুক্তি অংশীদারিত্ব ঘোষণা প্রতিবেদন বিশ্লেষক পূর্বাভাস রেকর্ড পতন উত্থান").split()
    text = " ".join(random.Random(seed).sample(words, 16))
    assert hub_news.HEADLINE_MIN_CHARS <= len(text) <= hub_news.HEADLINE_MAX_CHARS, len(text)
    return text


def test_title_duplicate_rules():
    stored = ["Bitcoin ETFs record $1.2 billion inflows as BTC climbs above 113,000 dollars"]
    assert hub_news.title_is_duplicate("Bitcoin ETFs see $1.2 billion inflow as BTC climbs above 113,000", stored)    # same story, other outlet
    assert not hub_news.title_is_duplicate("Bitcoin ETFs record $1.2 billion inflows as BTC climbs above 67,000 dollars", stored)   # other figure
    assert not hub_news.title_is_duplicate("Ethereum developers schedule the next network upgrade for spring", stored)
    assert not hub_news.title_is_duplicate("Bitcoin up", stored)                                        # too little to judge


def test_headline_similarity():
    a = mk_headline(1)
    assert hub_news.headline_is_similar(a, [a]) and hub_news.headline_is_similar(a + " 🚀!", [a])
    assert not hub_news.headline_is_similar(mk_headline(2), [a])


def test_parse_headline_json_and_caption():
    ok = hub_news.parse_headline_json('```json\n{"sentiment":"bullish","headline_bn":"হেডলাইন","emoji":"🚀"}\n```')
    assert ok == {"sentiment": "BULLISH", "headline_bn": "হেডলাইন", "emoji": "🚀"}
    assert hub_news.parse_headline_json('{"sentiment":"??","headline_bn":"x","emoji":"very long emoji text"}')["sentiment"] == "NEUTRAL"
    assert hub_news.parse_headline_json("not json") is None and hub_news.parse_headline_json('{"headline_bn":""}') is None
    footer = hub_core.Footer("https://t.me/tmcryptoupdate", "CRYPTO UPDATE")
    rss = hub_news.NewsItem("coindesk.com", "rss", "T", "S", "https://x.test/a?b=1&c=2")
    caption = hub_news.build_caption("শিরোনাম <b>", "BEARISH", "📉", rss, footer)
    assert "&lt;b&gt;" in caption and "MARKET HINT" in caption and "Source:" in caption
    assert caption.endswith('🔔 <b>Follow: <a href="https://t.me/tmcryptoupdate">CRYPTO UPDATE</a></b>')
    assert "Source:" not in hub_news.build_caption("h", "NEUTRAL", "⚪", hub_news.NewsItem("c", "telegram", "T", "S", "https://t.me/c/1"), footer)


RSS = b"""<?xml version="1.0"?><rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/"><channel><title>x</title>
<item><title>Bitcoin hits a new high</title><link>https://example.com/a?utm_source=x</link><pubDate>Fri, 04 Dec 2026 08:58:00 GMT</pubDate>
<description>&lt;p&gt;Details here. &lt;img src="https://example.com/p.jpg"&gt;&lt;/p&gt;</description><media:content url="https://example.com/m.jpg" medium="image"/></item>
<item><title></title><link>https://example.com/empty</link></item></channel></rss>"""


def test_parse_rss_and_link_hash():
    items = hub_news.parse_rss(RSS, "https://www.example.com/feed")
    assert len(items) == 1 and items[0].source_name == "example.com" and items[0].title == "Bitcoin hits a new high"
    assert items[0].images[0] == "https://example.com/m.jpg" and "https://example.com/p.jpg" in items[0].images
    assert items[0].published == datetime(2026, 12, 4, 8, 58, tzinfo=timezone.utc)
    assert items[0].link_hash == hub_news.NewsItem("x", "rss", "t", "s", "https://www.example.com/a").link_hash     # tracking params and www do not matter


CHANNEL_HTML = """<div class="tgme_widget_message_wrap"><div class="tgme_widget_message" data-post="WatcherGuru/123">
<a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn.example/pic.jpg')"></a>
<div class="tgme_widget_message_text">BREAKING: Bitcoin hits new high</div><time datetime="2026-12-04T09:00:00+00:00"></time></div></div>
<div class="tgme_widget_message_wrap"><div class="tgme_widget_message" data-post="WatcherGuru/124"><a class="tgme_widget_message_photo_wrap" style=""></a></div></div>"""


def test_parse_channel_html():
    items = hub_news.parse_channel_html(CHANNEL_HTML, "WatcherGuru")
    assert len(items) == 1                                   # the photo-only post has no text and is skipped
    assert items[0].link == "https://t.me/WatcherGuru/123" and items[0].images == ["https://cdn.example/pic.jpg"]
    assert items[0].published == NOW and items[0].source_type == "telegram"


def test_freshness_floor():
    fresh = hub_news.NewsItem("s", "rss", "t", "s", "https://a", published=NOW - timedelta(minutes=2))
    old = hub_news.NewsItem("s", "rss", "t", "s", "https://b", published=NOW - timedelta(minutes=9))
    assert hub_news.is_fresh(fresh, NOW - timedelta(hours=1), NOW) and not hub_news.is_fresh(old, NOW - timedelta(hours=1), NOW)
    assert not hub_news.is_fresh(fresh, NOW - timedelta(minutes=1), NOW)     # published before the bot/channel went live


def test_news_images_are_4_3():
    from PIL import Image
    buf = io.BytesIO(); Image.new("RGB", (900, 900), "red").save(buf, "PNG")
    out = hub_news.prepare_source_image(buf.getvalue())
    assert out and Image.open(io.BytesIO(out)).size == (900, 675)            # exactly 4:3
    small = io.BytesIO(); Image.new("RGB", (64, 64), "red").save(small, "PNG")
    assert hub_news.prepare_source_image(small.getvalue()) is None            # icons are not news pictures


FF_PAGE = """var x = {days: [{"events":[
 {"id":1,"impactName":"high","currency":"USD","name":"Non-Farm Employment Change","dateline":1796000000,"forecast":"150K","previous":"140K","actual":""},
 {"id":2,"impactName":"low","currency":"USD","name":"Minor","dateline":1796000100},
 {"id":3,"impactName":"high","currency":"EUR","name":"ECB","dateline":1796000200}]}], time: 5};"""


def test_forex_factory_parsing_and_digest_text():
    events = hub_market.ff_parse_events(FF_PAGE)
    assert [e["name"] for e in events] == ["Non-Farm Employment Change"] and events[0]["forecast"] == "150K"
    follow = hub_core.Footer("https://t.me/tmcryptoupdate", "CRYPTO UPDATE").html()
    text = hub_market.digest_text(events, "৪ ডিসেম্বর ২০২৬", follow)
    assert "Non-Farm Employment Change" in text and text.endswith(follow)
    assert "কোনো high-impact ইভেন্ট নেই" in hub_market.digest_text([], "x", follow)


def test_event_messages_carry_follow_footer():
    ev = {"name": "CPI y/y", "currency": "USD", "forecast": "3.1%", "previous": "3.0%", "actual": "3.3%"}
    follow = hub_core.Footer("https://t.me/x", "CRYPTO UPDATE").html()
    assert hub_market.pre_event_message(ev, "বিশ্লেষণ", "সময়", follow).endswith(follow)
    msg = hub_market.impact_message(ev, "বিশ্লেষণ", {"BTC": 100.0, "ETH": None}, {"BTC": 101.0, "ETH": 5.0}, follow)
    assert "BTC: +1.00%" in msg and "ETH এখন: $5" in msg and msg.endswith(follow)


def test_ny_time_and_market_window():
    winter, off_w = hub_market.ny_now(datetime(2026, 12, 7, 14, 31, tzinfo=timezone.utc))
    summer, off_s = hub_market.ny_now(datetime(2026, 7, 6, 13, 31, tzinfo=timezone.utc))
    assert off_w == -5 and (winter.hour, winter.minute) == (9, 31) and winter.weekday() == 0
    assert off_s == -4 and (summer.hour, summer.minute) == (9, 31)
    assert hub_market.market_window_open(winter) and not hub_market.market_window_open(winter.replace(hour=11))
    tuesday = winter + timedelta(days=1)
    assert not hub_market.market_window_open(tuesday, "monday") and hub_market.market_window_open(tuesday, "weekdays")
    assert not hub_market.market_window_open(winter + timedelta(days=5), "weekdays")      # Saturday


MARKET_DATA = {"state": "REGULAR",
               "sectors": [{"sym": s, "name": n, "pct": (i - 5) * 0.4} for i, (s, n) in enumerate(hub_market.US_SECTORS)],
               "megas": [{"sym": s, "pct": (i - 12) * 0.2, "price": 100.0 + i} for i, s in enumerate(hub_market.US_MEGACAPS)]}


def test_market_caption_fits_telegram_limit_and_heatmap_renders():
    follow = hub_core.Footer("https://t.me/x", "CRYPTO UPDATE").html()
    caption = hub_market.market_caption(MARKET_DATA, "বিশ্লেষণ " * 400, "৭ ডিসেম্বর ২০২৬", "রাত ৮:৩০", follow)
    assert len(caption) <= 1024 and follow in caption
    png = hub_market.render_heatmap(MARKET_DATA["sectors"], MARKET_DATA["megas"], "7 Dec 2026")
    from PIL import Image
    assert png and Image.open(io.BytesIO(png)).size == (1280, 960)


def test_bengali_time_formats():
    assert hub_core.bd_time_str(datetime(2026, 10, 2, 12, 30, tzinfo=timezone.utc).timestamp()) == "০২ অক্টোবর ২০২৬, সন্ধ্যা ৬:৩০"
    assert hub_core.bd_clock(9, 5) == "সকাল ৯:০৫"


# ================================================================= Gemini key manager
class FakeGemini:
    """client_factory: behaviour per API key. A value is a text to return or an Exception to raise."""
    def __init__(self, behaviour): self.behaviour, self.calls = behaviour, []

    def __call__(self, key):
        outer = self
        class Models:
            async def generate_content(self, model, contents):
                outer.calls.append((key, model))
                result = outer.behaviour[key]
                result = result(model) if callable(result) else result
                if isinstance(result, Exception): raise result
                return SimpleNamespace(text=result)
        return SimpleNamespace(aio=SimpleNamespace(models=Models()))


class MemStore:
    def __init__(self, **values): self.values = values
    async def get(self, name, default=None): return self.values.get(name, hub_core.DEFAULTS.get(name, default))


def make_runtime(behaviour, main="KEY-MAIN", backup="", env=""):
    rt = hub_core.HubRuntime()
    rt.store = MemStore(gemini_key=main, gemini_backup_key=backup)
    rt.env_gemini_key = env
    rt.bot = None
    notes = []
    async def notify(text, **kw): notes.append((text, kw))
    rt.notify_admins = notify
    factory = FakeGemini(behaviour)
    rt.gemini = GeminiPool(rt, "model-a", "model-b", factory)
    return rt, factory, notes


def test_classify_errors():
    assert classify_gemini_error(Exception("403 PERMISSION_DENIED api key")) == "auth"
    assert classify_gemini_error(Exception("429 RESOURCE_EXHAUSTED quota")) == "quota"
    assert classify_gemini_error(Exception("503 UNAVAILABLE high demand")) == "overloaded"
    assert classify_gemini_error(Exception("404 model not found")) == "model"
    assert classify_gemini_error(asyncio.TimeoutError()) == "timeout" and classify_gemini_error(Exception("boom")) == "other"


def test_gemini_main_works_and_model_fallback():
    rt, factory, notes = make_runtime({"KEY-MAIN": lambda model: Exception("503 overloaded") if model == "model-a" else "hello"})
    assert run(rt.gemini.generate("p")) == "hello"
    assert [m for _, m in factory.calls] == ["model-a", "model-b"] and not notes and rt.gemini.last_ok_label == "main"


def test_gemini_switches_to_backup_key_and_tells_admins_once():
    rt, factory, notes = make_runtime({"KEY-MAIN": Exception("403 API key not valid"), "KEY-BACKUP": "from backup"}, backup="KEY-BACKUP")
    assert run(rt.gemini.generate("p")) == "from backup" and rt.gemini.last_ok_label == "backup"
    assert any("Running on the backup Gemini key" in t for t, _ in notes)
    n_calls = len(factory.calls)
    assert run(rt.gemini.generate("p")) == "from backup"
    assert [k for k, _ in factory.calls[n_calls:]] == ["KEY-BACKUP"]           # the dead main key is not hammered on every call


def test_gemini_all_keys_failing_raises_and_notifies():
    rt, _, notes = make_runtime({"KEY-MAIN": Exception("429 quota exceeded")})
    with pytest.raises(GeminiUnavailable) as err: run(rt.gemini.generate("p"))
    assert err.value.kind == "quota" and notes and notes[0][1].get("gemini_button") and rt.gemini.last_error[0] == "quota"
    rt2, _, notes2 = make_runtime({}, main="")
    with pytest.raises(GeminiUnavailable) as err2: run(rt2.gemini.generate("p"))
    assert err2.value.kind == "nokey" and notes2


def test_gemini_env_key_is_the_default_and_check_key():
    rt, _, _ = make_runtime({"ENVKEY": "ok"}, main="", env="ENVKEY")
    assert run(rt.gemini.generate("p")) == "ok"
    rt, _, _ = make_runtime({"GOOD": "ok", "BAD": Exception("403 api key invalid"), "BUSY": Exception("429 quota"), "NET": Exception("boom")})
    assert run(rt.gemini.check_key("GOOD")) == (True, "ok") and run(rt.gemini.check_key("BAD")) == (False, "auth")
    assert run(rt.gemini.check_key("BUSY")) == (True, "quota") and run(rt.gemini.check_key("NET"))[0] is False


# ================================================================= channel wrapper
class FakeBot:
    def __init__(self):
        self.calls, self._id, self.fail = [], 100, {}
        self.me = SimpleNamespace(id=999, username="mybot_bot")
        self.member = SimpleNamespace(status="administrator", can_post_messages=True, can_edit_messages=True, can_delete_messages=True)
        self.chat = SimpleNamespace(id=-100123, type="channel", username="mychan", title="My Channel")

    def _do(self, name, *a, **kw):
        self.calls.append((name, a, kw))
        if name in self.fail: raise self.fail[name]
        self._id += 1
        return SimpleNamespace(message_id=self._id)

    async def send_message(self, *a, **kw): return self._do("send_message", *a, **kw)
    async def send_photo(self, *a, **kw):
        kw = dict(kw); photo = kw.get("photo")
        if hasattr(photo, "read"): kw["photo"] = photo.read()                  # keep the bytes for assertions
        return self._do("send_photo", *a, **kw)
    async def pin_chat_message(self, *a, **kw): return self._do("pin", *a, **kw)
    async def unpin_chat_message(self, *a, **kw): return self._do("unpin", *a, **kw)
    async def edit_message_text(self, *a, **kw): return self._do("edit", *a, **kw)
    async def delete_message(self, *a, **kw): self._do("delete", *a, **kw); return True
    async def get_me(self): return self.me
    async def get_chat(self, target): self.calls.append(("get_chat", (target,), {})); return self.chat
    async def get_chat_member(self, chat_id, user_id): return self.member

    def of(self, name): return [c for c in self.calls if c[0] == name]


def test_channel_wrapper_detects_lost_channel_but_not_parse_errors():
    from telegram.error import BadRequest, Forbidden
    bot = FakeBot(); ch = Channel(bot, -100123)
    assert run(ch.send_text("hi")) == 101
    bot.fail["send_message"] = Forbidden("Forbidden: bot was kicked from the channel chat")
    with pytest.raises(ChannelLost): run(ch.send_text("hi"))
    bot.fail["send_message"] = BadRequest("Bad Request: chat not found")
    with pytest.raises(ChannelLost): run(ch.send_text("hi"))
    bot.fail["send_message"] = BadRequest("Bad Request: can't parse entities")
    assert run(ch.send_text("<b>")) is None                                    # a bad message is not a lost channel
    bot.fail["delete"] = BadRequest("Bad Request: message to delete not found")
    assert run(ch.delete(5)) is False


# ================================================================= scenarios against PostgreSQL
TABLES = "hub_kv, hub_coins, hub_milestone_alerts, hub_posted_items, hub_events, hub_natural_posts, hub_market_posts"


def with_hub(body, *, bot=None, gemini=None):
    """Run ``body(store, bot)`` on a clean schema with HUB wired to a fake bot, an active channel and a fake Gemini."""
    import asyncpg
    async def go():
        pool = await asyncpg.create_pool(DB_URL, min_size=1, max_size=3)
        try:
            await pool.execute(f"DROP TABLE IF EXISTS {TABLES}")
            fake = bot or FakeBot()
            HUB.get_db = lambda: pool; HUB.store = None; HUB.bot = fake; HUB.admin_ids = {1}
            HUB.started_at = datetime.now(timezone.utc) - timedelta(hours=1)
            HUB.last_post.clear(); HUB.last_error.clear(); HUB._notified.clear()
            HUB.gemini = GeminiPool(HUB, "m1", "m2", FakeGemini({"K": "x"})); HUB.env_gemini_key = "K"
            store = await HUB.ensure_store()
            await store.put("channel_status", "active"); await store.put("channel_id", "-100123")
            if gemini: HUB.gemini.generate = gemini
            return await body(store, fake)
        finally:
            await pool.close()
    return run(go())


def gemini_replying(table):
    async def generate(prompt, **kw):
        for title, (sentiment, headline) in table.items():
            if f"খবরের শিরোনাম: {title}" in prompt:
                return json.dumps({"sentiment": sentiment, "headline_bn": headline, "emoji": "📰"}, ensure_ascii=False)
        raise AssertionError("unexpected prompt")
    return generate


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(hub_news, "AI_DELAY", (0, 0)); monkeypatch.setattr(hub_news, "POST_DELAY", 0)
    monkeypatch.setattr(hub_news, "ENABLE_AI_IMAGE", False); monkeypatch.setattr(hub_market, "YAHOO_GAP", 0)
    monkeypatch.setattr(hub_market, "_cal_cache", {"fetched_at": 0.0, "events": []})


def news(i, title, minutes_ago=1, images=()):
    return hub_news.NewsItem("coindesk.com", "rss", title, "summary", f"https://news.test/{i}", list(images), datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))


@needs_db
def test_store_settings_and_claims():
    async def body(store, bot):
        assert await store.get("follow_label") == "CRYPTO UPDATE" and await store.get("gemini_key") is None
        await store.put("follow_label", "X"); assert await store.get("follow_label") == "X"
        await store.put("follow_label", None); assert await store.get("follow_label") == "CRYPTO UPDATE"
        assert await store.claim("day:a") and not await store.claim("day:a")
        await store.release("day:a"); assert await store.claim("day:a")
        assert {r["symbol"] for r in await store.fetch("SELECT symbol FROM hub_coins")} == {"BTC/USDT", "ETH/USDT"}
        await store.init(); assert len(await store.fetch("SELECT 1 FROM hub_coins")) == 2           # init is idempotent
    with_hub(body)


@needs_db
def test_news_cycle_posts_with_footer_skips_duplicates_and_tracks_neutral():
    h1, h2 = mk_headline(11), mk_headline(12)
    gem = gemini_replying({"Bitcoin ETF inflows reach record": ("BULLISH", h1), "Ethereum network upgrade is scheduled": ("NEUTRAL", h2),
                           "Bitcoin ETF inflows hit a record": ("BULLISH", mk_headline(13))})
    async def body(store, bot):
        items = [news(1, "Bitcoin ETF inflows reach record", 1), news(2, "Ethereum network upgrade is scheduled", 2), news(3, "Old story from earlier", 30)]
        stats = await hub_news.run_news_cycle(items)
        assert stats["posted"] == 2 and stats["fresh"] == 2
        texts = [c[1][1] for c in bot.of("send_message")]
        assert len(texts) == 2 and all('Follow: <a href="https://t.me/tmcryptoupdate">CRYPTO UPDATE</a>' in t for t in texts)
        assert h1 in texts[0] and "BULLISH" in texts[0] and "https://news.test/1" in texts[0]
        # same links again: nothing new. Same story from another outlet: dropped before Gemini is called.
        again = await hub_news.run_news_cycle(items + [news(4, "Bitcoin ETF inflows reach record", 1)])
        assert again["posted"] == 0 and len(bot.of("send_message")) == 2
        assert await store.fetchval("SELECT count(*) FROM hub_natural_posts") == 1             # only the NEUTRAL one is tracked
        assert await store.fetchval("SELECT count(*) FROM hub_posted_items WHERE posted") == 2
    with_hub(body, gemini=gem)


@needs_db
def test_news_neutral_posts_are_deleted_after_an_hour_and_only_those():
    gem = gemini_replying({"Neutral story one": ("NEUTRAL", mk_headline(21)), "Bullish story two": ("BULLISH", mk_headline(22))})
    async def body(store, bot):
        await hub_news.run_news_cycle([news(1, "Neutral story one"), news(2, "Bullish story two")])
        ch = await HUB.channel()
        assert await hub_news.delete_expired_natural(ch, store, time.time() + 600) == 0          # too early
        assert await hub_news.delete_expired_natural(ch, store, time.time() + 3700) == 1
        assert len(bot.of("delete")) == 1 and await hub_news.delete_expired_natural(ch, store, time.time() + 7200) == 0
    with_hub(body, gemini=gem)


@needs_db
def test_news_quiet_hours_gemini_down_and_lost_channel():
    from telegram.error import Forbidden
    gem = gemini_replying({"Story": ("BULLISH", mk_headline(31))})
    async def quiet(store, bot):
        await store.put("quiet_enabled", "1"); await store.put("quiet_start", "00:00"); await store.put("quiet_end", "23:59")
        assert (await hub_news.run_news_cycle([news(1, "Story")]))["posted"] == 0 and not bot.of("send_message")
    with_hub(quiet, gemini=gem)

    async def down(generate_prompt, **kw): raise GeminiUnavailable("auth")
    async def body_down(store, bot):
        stats = await hub_news.run_news_cycle([news(1, "Story"), news(2, "Story two")])
        assert stats["posted"] == 0 and not bot.of("send_message") and "news" in HUB.last_error
        assert await store.fetchval("SELECT count(*) FROM hub_posted_items") == 0               # not recorded: retried while still fresh
    with_hub(body_down, gemini=down)

    async def body_lost(store, bot):
        bot.fail["send_message"] = Forbidden("Forbidden: bot was kicked from the channel chat")
        await hub_news.run_news_cycle([news(1, "Story")])
        assert await store.get("channel_status") == "lost"
        assert (await hub_news.run_news_cycle([news(2, "Story")]))["fetched"] == 0              # nothing runs while lost
    with_hub(body_lost, gemini=gem)


@needs_db
def test_news_source_picture_is_sent_as_photo(monkeypatch):
    from PIL import Image
    buf = io.BytesIO(); Image.new("RGB", (800, 800), "blue").save(buf, "PNG")
    async def fake_download(session, url): return hub_news.prepare_source_image(buf.getvalue())
    monkeypatch.setattr(hub_news, "download_source_image", fake_download)
    gem = gemini_replying({"With picture": ("BULLISH", mk_headline(41))})
    async def body(store, bot):
        await hub_news.run_news_cycle([news(1, "With picture", images=["https://img.test/1.jpg"])])
        photo = bot.of("send_photo")
        assert len(photo) == 1 and Image.open(io.BytesIO(photo[0][2]["photo"])).size == (800, 600) and "CRYPTO UPDATE" in photo[0][2]["caption"]
    with_hub(body, gemini=gem)


def fake_card(symbol, name, number, change, candles, logo_bytes=None):
    buf = io.BytesIO(f"card:{symbol}:{number}:{change}".encode()); return buf


@needs_db
def test_price_milestones_baseline_cooldown_and_card_mode(monkeypatch):
    HUB.make_card = fake_card
    async def no_logo(symbol): return None
    HUB.fetch_logo = no_logo
    price = {"v": 79_900.0}
    async def snap(symbol): return {"price": price["v"], "pct": 1.5, "candles": [[0, 1, 2, 0.5, 1.5, 9]] * 5}
    monkeypatch.setattr(hub_market, "fetch_snapshot", snap)
    async def body(store, bot):
        row = lambda: store.fetchrow("SELECT * FROM hub_coins WHERE symbol='BTC/USDT'")   # noqa: E731
        ch = await HUB.channel()
        assert await hub_market.check_milestones(ch, store, await row(), await snap("BTC/USDT")) == 0     # first sight: baseline only
        assert not bot.calls and (await row())["last_milestone"] == 79_500
        price["v"] = 80_600.0                                                                      # jumps over 80,000 and 80,500
        assert await hub_market.check_milestones(ch, store, await row(), await snap("BTC/USDT")) == 2
        photos = bot.of("send_photo")
        assert [p[2]["caption"] for p in photos] == ['📈 $80,000 <a href="https://t.me/tmmusa73">@btc_price</a>', '📈 $80,500 <a href="https://t.me/tmmusa73">@btc_price</a>']
        assert photos[0][2]["photo"].startswith(b"card:BTC/USDT:80600.0")                           # default: the card shows the live price
        price["v"] = 79_900.0; await hub_market.check_milestones(ch, store, await row(), await snap("BTC/USDT"))
        price["v"] = 80_100.0                                                                      # 80,000 crossed again inside 24 h
        assert await hub_market.check_milestones(ch, store, await row(), await snap("BTC/USDT")) == 0
    with_hub(body)

    async def body2(store, bot):
        ch = await HUB.channel(); price["v"] = 79_900.0
        r = lambda: store.fetchrow("SELECT * FROM hub_coins WHERE symbol='BTC/USDT'")   # noqa: E731
        await hub_market.check_milestones(ch, store, await r(), await snap("BTC/USDT"))
        await store.put("card_number", "milestone"); price["v"] = 80_100.0
        assert await hub_market.check_milestones(ch, store, await r(), await snap("BTC/USDT")) == 1
        assert bot.of("send_photo")[0][2]["photo"].startswith(b"card:BTC/USDT:80000.0")            # milestone mode: the crossed level
    with_hub(body2)


@needs_db
def test_price_falls_back_to_text_when_card_fails_and_retries_when_send_fails(monkeypatch):
    def broken_card(*a, **kw): raise RuntimeError("no font")
    HUB.make_card = broken_card
    async def no_logo(symbol): return None
    HUB.fetch_logo = no_logo
    price = {"v": 79_900.0}
    async def snap(symbol): return {"price": price["v"], "pct": -1.0, "candles": [[0, 1, 2, 0.5, 1.5, 9]] * 5}
    monkeypatch.setattr(hub_market, "fetch_snapshot", snap)
    async def body(store, bot):
        ch = await HUB.channel(); HUB.make_card = broken_card
        r = lambda: store.fetchrow("SELECT * FROM hub_coins WHERE symbol='BTC/USDT'")   # noqa: E731
        await hub_market.check_milestones(ch, store, await r(), await snap("x"))
        price["v"] = 80_100.0
        assert await hub_market.check_milestones(ch, store, await r(), await snap("x")) == 1
        assert bot.of("send_message")[0][1][1].startswith("📈 $80,000")                           # text only, the alert is not lost
        from telegram.error import TimedOut
        price["v"] = 79_900.0; await hub_market.check_milestones(ch, store, await r(), await snap("x"))
        bot.fail["send_message"] = TimedOut("slow"); price["v"] = 80_400.0
        await store.execute("DELETE FROM hub_milestone_alerts")
        assert await hub_market.check_milestones(ch, store, await r(), await snap("x")) == 0
        assert (await r())["last_price"] == 79_900.0                                              # baseline did not move: next pass retries
        bot.fail.clear()
        assert await hub_market.check_milestones(ch, store, await r(), await snap("x")) == 1
    with_hub(body)


@needs_db
def test_flash_drop_once_per_day_and_per_coin_limit():
    async def body(store, bot):
        ch = await HUB.channel()
        btc = await store.fetchrow("SELECT * FROM hub_coins WHERE symbol='BTC/USDT'"); eth = await store.fetchrow("SELECT * FROM hub_coins WHERE symbol='ETH/USDT'")
        candles = [[0, 52000 - i * 150, 52100 - i * 150, 51800 - i * 150, 51900 - i * 150, 1] for i in range(10)]
        assert not await hub_market.check_flash_drop(ch, store, btc, {"price": 70_000.0, "pct": -4.9})      # above the -5 limit
        assert await hub_market.check_flash_drop(ch, store, btc, {"price": 50_531.0, "pct": -5.2, "candles": candles})
        assert not await hub_market.check_flash_drop(ch, store, btc, {"price": 49_000.0, "pct": -6.0})      # already sent today
        assert not await hub_market.check_flash_drop(ch, store, eth, {"price": 2000.0, "pct": -6.0})        # ETH needs -7
        photo = bot.of("send_photo")[0][2]
        assert photo["photo"].startswith(b"\x89PNG") and "ফ্ল্যাশ-ক্র্যাশ অ্যালার্ট: BTC" in photo["caption"] and "-5.20%" in photo["caption"]
        assert photo["caption"].rstrip().endswith("CRYPTO UPDATE</a></b>")
    with_hub(body)


@needs_db
def test_flash_alert_falls_back_to_text_when_the_card_fails(monkeypatch):
    def broken(*a, **kw): raise RuntimeError("no font")
    monkeypatch.setattr(hub_cards, "make_flash_card", broken)
    async def body(store, bot):
        ch = await HUB.channel(); eth = await store.fetchrow("SELECT * FROM hub_coins WHERE symbol='ETH/USDT'")
        assert await hub_market.check_flash_drop(ch, store, eth, {"price": 2000.0, "pct": -7.5})
        assert not bot.of("send_photo") and "ফ্ল্যাশ-ক্র্যাশ অ্যালার্ট: ETH" in bot.of("send_message")[0][1][1]
    with_hub(body)


def test_card_images_render_for_up_down_logo_and_missing_data():
    from PIL import Image
    candles = [[0, 100, 103, 99, 102], [0, 102, 104, 101, 101], [0, 101, 102, 97, 98], [0, 98, 99, 95, 96], [0, 96, 98, 94, 97]]
    logo = io.BytesIO(); Image.new("RGB", (64, 64), "orange").save(logo, "PNG")
    for fn, args in ((hub_cards.make_price_card, (80_100.0, 2.4)), (hub_cards.make_price_card, (80_100.0, -3.1)), (hub_cards.make_flash_card, (50_531.0, -5.15))):
        for symbol, name, lg in (("BTC/USDT", "bitcoin", None), ("ETH/USDT", "ethereum", logo.getvalue()), ("PEPE/USDT", "pepe", None)):
            img = Image.open(fn(symbol, name, args[0], args[1], candles * 2, logo_bytes=lg) if lg else fn(symbol, name, args[0], args[1], candles * 2))
            assert img.size == (1600, 510)
    assert Image.open(hub_cards.make_price_card("SHIB/USDT", "Shib", 0.00001234, 1.0, [])).size == (1600, 510)    # no candles, tiny price
    assert Image.open(hub_cards.make_flash_card("BTC/USDT", "Bitcoin", 50_000, -6.0, [])).size == (1600, 510)    # no chart data
    assert hub_cards._price_text(80_100.0) == "$80,100" and hub_cards._price_text(2650.5) == "$2,650.50" and hub_cards._price_text(0.00001234) == "$0.00001234"


def make_event(offset_min, name="Core CPI m/m", actual="", ff_id=77):
    return {"ff_id": ff_id, "name": name, "dateline": int(time.time() + offset_min * 60), "currency": "USD", "forecast": "0.3%", "previous": "0.2%", "actual": actual}


@needs_db
def test_economic_event_stages_pin_edit_unpin(monkeypatch):
    ev = make_event(55)
    calendar = [ev]
    async def fake_calendar(force=False, session=None): return [dict(e) for e in calendar]
    monkeypatch.setattr(hub_market, "fetch_economic_events", fake_calendar)
    prices = {"BTC/USDT": 100_000.0, "ETH/USDT": 4_000.0}
    async def spot(symbol): return prices[symbol]
    monkeypatch.setattr(hub_market, "spot_price", spot)
    async def gemini_down(prompt, **kw): raise GeminiUnavailable("quota")
    async def body(store, bot):
        key = hub_market.event_key(ev)
        await hub_market.check_economic_events()                                  # 55 min before: T-60 passed -> analysis + pin
        assert len(bot.of("send_message")) == 1 and len(bot.of("pin")) == 1 and "Core CPI m/m" in bot.of("send_message")[0][1][1]
        assert "Follow: <a" in bot.of("send_message")[0][1][1] and (await store.fetchrow("SELECT stage FROM hub_events WHERE event_key=$1", key))["stage"] == 1
        await hub_market.check_economic_events(); assert len(bot.of("send_message")) == 1             # a second pass sends nothing new
        await hub_market.check_economic_events(now=ev["dateline"] - 25 * 60)                          # T-30: the same message is edited and pinned again
        assert len(bot.of("edit")) == 1 and "৩০ মিনিট বাকি" in bot.of("edit")[0][1][0] and len(bot.of("pin")) == 2 and len(bot.of("send_message")) == 1
        prices["BTC/USDT"] = 101_000.0; calendar[0]["actual"] = "0.4%"
        await hub_market.check_economic_events(now=ev["dateline"] + 16 * 60)                          # result + impact, then unpin
        result = bot.of("send_message")[1][1][1]
        assert "আসল: <b>0.4%</b>" in result and "BTC: +1.00%" in result and len(bot.of("unpin")) == 1
        row = await store.fetchrow("SELECT stage, actual FROM hub_events WHERE event_key=$1", key)
        assert (row["stage"], row["actual"]) == (3, "0.4%")
        await hub_market.check_economic_events(now=ev["dateline"] + 30 * 60); assert len(bot.of("send_message")) == 2
    with_hub(body, gemini=gemini_down)


@needs_db
def test_event_that_already_ended_is_not_announced_and_t30_without_t60(monkeypatch):
    old, soon = make_event(-40, "Old", ff_id=1), make_event(25, "Soon", ff_id=2)
    async def fake_calendar(force=False, session=None): return [old, soon]
    monkeypatch.setattr(hub_market, "fetch_economic_events", fake_calendar)
    async def spot(symbol): return 1.0
    monkeypatch.setattr(hub_market, "spot_price", spot)
    async def gemini_down(prompt, **kw): raise GeminiUnavailable("quota")
    async def body(store, bot):
        await hub_market.check_economic_events()
        texts = " ".join(c[1][1] for c in bot.of("send_message"))
        assert "Old" not in texts and "Soon" in texts                                  # missed event stays silent; T-60 is sent late for the next one
        assert len(bot.of("edit")) == 1 and len(bot.of("pin")) == 2                    # and straight away turned into the 30-minute update
    with_hub(body, gemini=gemini_down)


@needs_db
def test_morning_digest_once_per_day_inside_the_window(monkeypatch):
    today_event = int(datetime(2026, 12, 4, 13, 30, tzinfo=timezone.utc).timestamp())
    async def fake_calendar(force=False, session=None):
        hub_market._cal_cache["fetched_at"] = time.time()
        return [{"ff_id": 5, "name": "Unemployment Claims", "dateline": today_event, "currency": "USD", "forecast": "220K", "previous": "219K", "actual": ""}]
    monkeypatch.setattr(hub_market, "fetch_economic_events", fake_calendar)
    bd = lambda h, m=0: datetime(2026, 12, 4, h, m, tzinfo=hub_core.BD_TZ)   # noqa: E731
    async def body(store, bot):
        assert not await hub_market.check_morning_digest(bd(8, 30))                     # before the window
        assert await hub_market.check_morning_digest(bd(9, 5))
        assert not await hub_market.check_morning_digest(bd(9, 6)) and not await hub_market.check_morning_digest(bd(11, 0))
        text = bot.of("send_message")[0][1][1]
        assert "Unemployment Claims" in text and "Follow: <a" in text and len(bot.of("send_message")) == 1
        assert await hub_market.check_morning_digest(bd(9, 5).replace(day=5))              # the next day is a new slot
    with_hub(body)
    async def retry(store, bot):
        bot.fail["send_message"] = __import__("telegram.error", fromlist=["TimedOut"]).TimedOut("slow")
        assert not await hub_market.check_morning_digest(bd(9, 5))
        bot.fail.clear(); assert await hub_market.check_morning_digest(bd(9, 20))        # a failed send does not use up the day
    with_hub(retry)
    async def custom(store, bot):
        await store.put("digest_hour", "10")
        assert not await hub_market.check_morning_digest(bd(9, 30)) and await hub_market.check_morning_digest(bd(10, 1))
    with_hub(custom)


@needs_db
def test_us_market_open_post_pin_and_unpin(monkeypatch):
    async def data(): return MARKET_DATA
    monkeypatch.setattr(hub_market, "fetch_us_market_data", data)
    monday = datetime(2026, 12, 7, 14, 40, tzinfo=timezone.utc)                           # 09:40 in New York
    async def body(store, bot):
        assert not await hub_market.check_us_market_open(datetime(2026, 12, 8, 14, 40, tzinfo=timezone.utc))   # Tuesday: monday-only setting
        assert await hub_market.check_us_market_open(monday)
        photo = bot.of("send_photo")
        assert len(photo) == 1 and "ইউএস মার্কেট ওপেন" in photo[0][2]["caption"] and "Follow: <a" in photo[0][2]["caption"] and len(bot.of("pin")) == 1
        assert not await hub_market.check_us_market_open(monday + timedelta(minutes=5)) and len(bot.of("send_photo")) == 1   # once per day
        await hub_market.unpin_expired_market_posts(await HUB.channel(), store, time.time() + 3600); assert not bot.of("unpin")
        await hub_market.unpin_expired_market_posts(await HUB.channel(), store, time.time() + 11 * 3600); assert len(bot.of("unpin")) == 1
    with_hub(body)

    async def with_event_pin(store, bot):
        await store.execute("INSERT INTO hub_events(event_key,name,event_time_utc,stage) VALUES('e','x',1,1)")
        assert await hub_market.check_us_market_open(monday) and not bot.of("pin")            # a live event pin has priority
    with_hub(with_event_pin)

    async def no_data():  return None
    monkeypatch.setattr(hub_market, "fetch_us_market_data", no_data)
    async def holiday(store, bot):
        assert not await hub_market.check_us_market_open(monday) and not await hub_market.check_us_market_open(monday + timedelta(minutes=1))
        monkeypatch.setattr(hub_market, "fetch_us_market_data", data)
        assert await hub_market.check_us_market_open(monday + timedelta(minutes=2))          # data came back inside the window: still posts
    with_hub(holiday)


# ================================================================= menu logic
@needs_db
def test_channel_connect_flow_activation_and_watch():
    async def body(store, bot):
        await store.put("channel_status", "")
        chat = bot.chat
        await hub_ui.set_channel(store, chat)
        assert await store.get("channel_status") == "waiting" and await store.get("channel_username") == "@mychan"
        bot.member = SimpleNamespace(status="member")
        active, message = await hub_ui.verify_and_activate(bot, store)
        assert not active and "mybot_bot" in message and "Post Messages" in message and await store.get("channel_status") == "waiting"
        bot.member = SimpleNamespace(status="administrator", can_post_messages=False, can_edit_messages=True, can_delete_messages=True)
        active, message = await hub_ui.verify_and_activate(bot, store)
        assert not active and "Post Messages is off" in message
        bot.member = SimpleNamespace(status="administrator", can_post_messages=True, can_edit_messages=False, can_delete_messages=True)
        active, message = await hub_ui.verify_and_activate(bot, store)
        assert active and "Channel connected" in message and "Edit Messages is off" in message and await store.get("channel_status") == "active"
        assert await store.get("channel_activated_at")
        # the bot gets demoted: the watcher marks the channel lost and DMs the admin; being re-added recovers it by itself
        bot.member = SimpleNamespace(status="member")
        await hub_ui.watch_channel()
        assert await store.get("channel_status") == "lost" and any(c[1][0] == 1 and "Channel connection lost" in c[1][1] for c in bot.of("send_message"))
        bot.member = SimpleNamespace(status="administrator", can_post_messages=True, can_edit_messages=True, can_delete_messages=True)
        await hub_ui.watch_channel()
        assert await store.get("channel_status") == "active"
    with_hub(body)


@needs_db
def test_changing_channel_forgets_old_pins_and_messages():
    async def body(store, bot):
        await store.execute("INSERT INTO hub_natural_posts(message_id,posted_at) VALUES(5, 1)")
        await store.execute("INSERT INTO hub_market_posts(message_id,posted_at,day,pinned) VALUES(6, 1, 'd', TRUE)")
        await store.execute("INSERT INTO hub_events(event_key,name,event_time_utc,stage) VALUES('e','x',1,2)")
        await hub_ui.set_channel(store, SimpleNamespace(id=-100999, username=None, title="Other"))
        assert await store.fetchval("SELECT deleted FROM hub_natural_posts") is True and await store.fetchval("SELECT pinned FROM hub_market_posts") is False
        assert await store.fetchval("SELECT stage FROM hub_events") == 3 and await store.get("channel_username") == ""
    with_hub(body)


@needs_db
def test_setting_answers_and_coin_management(monkeypatch):
    sent = []
    class Msg:
        async def reply_text(self, text, **kw): sent.append(text)
    upd = SimpleNamespace(effective_message=Msg())
    async def snap(symbol): return {"price": 20.0, "pct": 0, "candles": []} if symbol == "SOL/USDT" else None
    monkeypatch.setattr(hub_market, "fetch_snapshot", snap)
    async def body(store, bot):
        ask = lambda kind, text, arg="": hub_ui.answer_setting(upd, None, store, kind, arg, text)   # noqa: E731
        assert await ask("digest_hour", "১০") and await store.get("digest_hour") == "10"
        assert not await ask("digest_hour", "15") and not await ask("digest_hour", "abc")
        assert await ask("quiet", "23:00-06:00") and await store.get("quiet_enabled") == "1" and await store.get("quiet_end") == "06:00"
        assert not await ask("quiet", "late night")
        assert await ask("follow_url", "https://t.me/new") and await store.get("follow_url") == "https://t.me/new"
        assert not await ask("follow_url", "javascript:alert(1)")
        assert await ask("follow_label", "MY CHANNEL") and (await HUB.footer()).html().endswith('<a href="https://t.me/new">MY CHANNEL</a></b>')
        assert await ask("coin_add", "SOL 5 -9")
        row = await store.fetchrow("SELECT * FROM hub_coins WHERE symbol='SOL/USDT'"); assert (row["step"], row["flash_limit"]) == (5.0, -9.0)
        assert not await ask("coin_add", "NOPE 5")                                          # no price for this coin: rejected
        await store.execute("UPDATE hub_coins SET last_milestone=1, last_price=1 WHERE symbol='SOL/USDT'")
        assert await ask("cstep", "10", "SOL/USDT")
        row = await store.fetchrow("SELECT * FROM hub_coins WHERE symbol='SOL/USDT'"); assert row["step"] == 10.0 and row["last_milestone"] is None   # new step, new baseline
        assert await ask("cflash", "off", "SOL/USDT") and (await store.fetchrow("SELECT flash_limit FROM hub_coins WHERE symbol='SOL/USDT'"))["flash_limit"] is None
        assert not await ask("cflash", "soon", "SOL/USDT")
    with_hub(body)


@needs_db
def test_screens_render():
    async def body(store, bot):
        for screen in (hub_ui.home_screen, hub_ui.gemini_screen, hub_ui.settings_screen, hub_ui.coins_screen):
            text, markup = await screen(store)
            assert text and markup.inline_keyboard and not re.search(r"[\u0980-\u09ff]", text), "menu text must be English"
            for row in markup.inline_keyboard:
                for button in row: assert len(button.callback_data.encode()) <= 64, button.callback_data
        text, _ = await hub_ui.home_screen(store, bot)
        assert "all features enabled" in text and "Active" in text and "Post, Edit, Delete" in text and "Configured" in text and "(server default)" in text
        assert "Never" in text                                                                # nothing posted yet
        text, _ = await hub_ui.home_screen(store)
        await store.put("gemini_key", "AIzaSyABCDEFGHIJKLMN1234"); HUB.gemini.forget()
        text, _ = await hub_ui.gemini_screen(store)
        assert "AIza…1234" in text and "ABCDEFGHIJKLMN" not in text                          # keys are never shown in full
    with_hub(body)


@needs_db
def test_pending_input_survives_restart_and_expires():
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=1))
    async def body(store, bot):
        assert await hub_ui.get_pending(upd, store) is None
        await hub_ui.set_pending(upd, store, "channel")
        again = await hub_ui.get_pending(upd, store)                 # read back through the database, not memory
        assert again and again["kind"] == "channel"
        await store.put("pending_1", '{"kind": "channel", "arg": "", "at": 1}')
        assert await hub_ui.get_pending(upd, store) is None          # older than 10 minutes
        await hub_ui.set_pending(upd, store, "cstep", "BTC/USDT"); await hub_ui.clear_pending(upd, store)
        assert await hub_ui.get_pending(upd, store) is None
    with_hub(body)
