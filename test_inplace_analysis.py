"""Timeframe buttons edit the chart message and its explanation messages in place; /start-style user messages vanish."""
import asyncio
from types import SimpleNamespace

from telegram.error import BadRequest

import auto_cleanup
import bot as botmod
from auto_cleanup import CLEANER, NoticeCleaner, ephemeral


def run(coro): return asyncio.run(coro)


class FakeBot:
    def __init__(self, fail_edit_ids=()):
        self.edits, self.deleted, self.fail_edit_ids = [], [], set(fail_edit_ids)

    async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
        if message_id in self.fail_edit_ids: raise BadRequest("Message to edit not found")
        self.edits.append((message_id, text))

    async def delete_message(self, chat_id, message_id): self.deleted.append(message_id)


class FakeMessage:
    def __init__(self, bot, chat_id=7, message_id=100):
        self._bot, self.chat_id, self.message_id, self.sent = bot, chat_id, message_id, []

    def get_bot(self): return self._bot

    async def reply_text(self, text, **kw):
        self.sent.append(text)
        async def delete(): return True
        return SimpleNamespace(message_id=500 + len(self.sent), chat_id=self.chat_id, delete=delete)


def setup_function(_): botmod.ANALYSIS_TEXT_MSGS.clear()


def test_explanation_is_edited_in_place_not_resent():
    bot = FakeBot(); chart = FakeMessage(bot)
    botmod.remember_analysis_text(7, 100, [201])
    run(botmod.edit_analysis_text(chart, "নতুন বিশ্লেষণ"))
    assert [m for m, _ in bot.edits] == [201] and chart.sent == [] and bot.deleted == []
    assert botmod.ANALYSIS_TEXT_MSGS[(7, 100)] == [201]


def test_more_parts_are_sent_and_fewer_parts_are_deleted():
    bot = FakeBot(); chart = FakeMessage(bot)
    long_text = ("লাইন " * 30 + "\n\n") * 80                              # several parts
    parts = botmod._analysis_parts(long_text); assert len(parts) > 1
    botmod.remember_analysis_text(7, 100, [201])
    run(botmod.edit_analysis_text(chart, long_text))
    assert len(bot.edits) == 1 and len(chart.sent) == len(parts) - 1
    ids = botmod.ANALYSIS_TEXT_MSGS[(7, 100)]; assert len(ids) == len(parts)
    bot2 = FakeBot(); chart2 = FakeMessage(bot2); botmod.remember_analysis_text(7, 100, [301, 302, 303])
    run(botmod.edit_analysis_text(chart2, "ছোট"))
    assert bot2.deleted == [302, 303] and botmod.ANALYSIS_TEXT_MSGS[(7, 100)] == [301]


def test_a_vanished_explanation_message_is_replaced():
    bot = FakeBot(fail_edit_ids={201}); chart = FakeMessage(bot)
    botmod.remember_analysis_text(7, 100, [201])
    run(botmod.edit_analysis_text(chart, "text"))
    assert chart.sent == ["text"] and botmod.ANALYSIS_TEXT_MSGS[(7, 100)] == [501]


def test_unmodified_edit_is_not_an_error():
    class Same(FakeBot):
        async def edit_message_text(self, *a, **k): raise BadRequest("Bad Request: message is not modified")
    bot = Same(); chart = FakeMessage(bot); botmod.remember_analysis_text(7, 100, [201])
    run(botmod.edit_analysis_text(chart, "x"))
    assert chart.sent == [] and botmod.ANALYSIS_TEXT_MSGS[(7, 100)] == [201]


def test_record_store_is_bounded():
    for i in range(600): botmod.remember_analysis_text(1, i, [i])
    assert len(botmod.ANALYSIS_TEXT_MSGS) == 500 and (1, 0) not in botmod.ANALYSIS_TEXT_MSGS


def test_admin_command_message_is_scheduled_for_deletion(monkeypatch):
    tracked = []
    monkeypatch.setattr(CLEANER, "admin_ids", {42})
    monkeypatch.setattr(CLEANER, "track_later", lambda message, bot=None: tracked.append((message.message_id, bot)))

    @ephemeral
    async def start(update, context): return "ok"

    bot = object()
    admin_cmd = SimpleNamespace(message=SimpleNamespace(chat_id=42, message_id=9), callback_query=None)
    assert run(start(admin_cmd, SimpleNamespace(bot=bot))) == "ok" and tracked == [(9, bot)]
    other_user = SimpleNamespace(message=SimpleNamespace(chat_id=43, message_id=10))
    button_tap = SimpleNamespace(message=None, callback_query=SimpleNamespace())
    run(start(other_user, SimpleNamespace(bot=bot))); run(start(button_tap, SimpleNamespace(bot=bot)))
    assert tracked == [(9, bot)]                                          # non-admins and button taps are left alone


def test_run_request_edits_the_chart_message_in_place(monkeypatch):
    import pandas as pd
    from telegram import InputMediaPhoto

    frame = pd.DataFrame({"Close": [1.0, 2.0]}, index=pd.to_datetime(["2026-12-08 04:00", "2026-12-08 08:00"], utc=True))
    result = {"analysis_bn": "নতুন ব্যাখ্যা", "quant": {"breakout": {"state": "INSIDE_RANGE", "bullish_trigger": 3.0, "bearish_trigger": 1.0}, "live_price": 2.5}}

    class Cache:
        def __init__(self): self.d = {}
        def set(self, k, v, ttl=0): self.d[k] = v
        def get(self, k): return self.d.get(k)

    async def fetch_candles(request): return frame
    async def fetch_live_price(symbol): return {"source": "binance"}
    async def analyze(*a, **k): return result
    async def chart_async(*a, **k): return b"png"
    async def user_settings(uid): return {"detail_mode": "standard", "risk_mode": "balanced", "language": "bn", "chart_theme": None}
    fake_bot = SimpleNamespace(user_settings=user_settings, fetch_candles=fetch_candles, fetch_live_price=fetch_live_price, analyze=analyze,
                               chart_async=chart_async, cache=Cache(), semaphore=asyncio.Semaphore(1), db=None)
    monkeypatch.setattr(botmod, "BOT", fake_bot)
    monkeypatch.setattr(botmod, "make_pine_script", lambda *a, **k: "pine")
    monkeypatch.setattr(botmod, "apply_confirmation_mode", lambda *a, **k: None)
    monkeypatch.setattr(botmod, "lang_of", lambda s: "bn")

    tg = FakeBot()
    class Chart(FakeMessage):
        def __init__(self): super().__init__(tg); self.media = []; self.photos = 0; self.chat = SimpleNamespace(send_action=lambda *a, **k: asyncio.sleep(0))
        async def edit_media(self, media, reply_markup=None): self.media.append((media, reply_markup))
        async def reply_photo(self, **kw): self.photos += 1
    chart = Chart(); botmod.remember_analysis_text(7, 100, [201])
    update = SimpleNamespace(effective_message=chart, effective_user=SimpleNamespace(id=1), get_bot=lambda: tg)
    request = botmod.Request("BTC/USDT", "1h")

    run(botmod.run_request(update, request, edit_target=chart))
    assert chart.photos == 0 and chart.sent == []                                  # nothing new was sent (no status, no photo, no text)
    assert len(chart.media) == 1 and isinstance(chart.media[0][0], InputMediaPhoto) and "1H" in chart.media[0][0].caption
    assert chart.media[0][1].inline_keyboard[0][0].callback_data == "an|BTC|1h"    # buttons are refreshed for the new timeframe
    assert tg.edits == [(201, "নতুন ব্যাখ্যা")] and not botmod.ANALYSIS_BUSY


def _fake_env(monkeypatch, ai_text, ai_delay=0.05, fail=False):
    """A BOT whose analyze() returns at once with Python text and a slow 'Gemini' task."""
    import pandas as pd
    frame = pd.DataFrame({"Close": [1.0, 2.0]}, index=pd.to_datetime(["2026-12-08 04:00", "2026-12-08 08:00"], utc=True))
    calls = {"background": None}

    async def analyze(*a, **k):
        calls["background"] = k.get("ai_in_background")
        async def ai():
            await asyncio.sleep(ai_delay)
            if fail: raise RuntimeError("gemini down")
            return ai_text
        result = {"analysis_bn": "পাইথন হিসাব", "quant": {"breakout": {"state": "INSIDE_RANGE", "bullish_trigger": 3.0, "bearish_trigger": 1.0}, "live_price": 2.5}}
        if k.get("ai_in_background"): result["ai_task"] = asyncio.get_running_loop().create_task(ai())
        return result

    async def fetch_candles(request): return frame
    async def fetch_live_price(symbol): return {"source": "binance"}
    async def chart_async(*a, **k): return b"png"
    async def user_settings(uid): return {"detail_mode": "standard", "risk_mode": "balanced", "language": "bn", "chart_theme": None}
    class Cache:
        def set(self, *a, **k): pass
    monkeypatch.setattr(botmod, "BOT", SimpleNamespace(user_settings=user_settings, fetch_candles=fetch_candles, fetch_live_price=fetch_live_price,
                        analyze=analyze, chart_async=chart_async, cache=Cache(), semaphore=asyncio.Semaphore(1), db=None))
    monkeypatch.setattr(botmod, "make_pine_script", lambda *a, **k: "pine")
    monkeypatch.setattr(botmod, "apply_confirmation_mode", lambda *a, **k: None)
    monkeypatch.setattr(botmod, "lang_of", lambda s: "bn")
    return calls


class Chart2(FakeMessage):
    def __init__(self, tg):
        super().__init__(tg); self.photos = []; self.media = []
        self.chat = SimpleNamespace(send_action=lambda *a, **k: asyncio.sleep(0))
    async def edit_media(self, media, reply_markup=None): self.media.append(media)
    async def reply_photo(self, **kw):
        self.photos.append(kw); return Chart2Photo(self._bot)


class Chart2Photo(FakeMessage):
    def __init__(self, tg): super().__init__(tg, message_id=900)


def _update(chart, tg): return SimpleNamespace(effective_message=chart, effective_user=SimpleNamespace(id=1), get_bot=lambda: tg)


def test_new_request_shows_chart_and_python_text_first_then_swaps_in_the_ai_text(monkeypatch):
    calls = _fake_env(monkeypatch, "Gemini ব্যাখ্যা")
    tg = FakeBot(); msg = Chart2(tg)
    sent_first = []
    async def body():
        # observe what the user sees before Gemini finishes
        task = asyncio.create_task(botmod.run_request(_update(msg, tg), botmod.Request("BTC/USDT", "4h")))
        await asyncio.sleep(0.02)
        sent_first.extend(msg.sent); assert not task.done()            # chart + text already out while Gemini is still working
        await task
    run(body())
    assert calls["background"] is True
    assert len(msg.photos) == 1 and "AI ব্যাখ্যা তৈরি হচ্ছে" in sent_first[1] and "পাইথন হিসাব" in sent_first[1]
    assert len(msg.sent) == 2                                             # status line + ONE explanation message, which was then edited
    assert tg.edits and tg.edits[-1][1] == "Gemini ব্যাখ্যা" and "⏳" not in tg.edits[-1][1]
    assert not botmod.ANALYSIS_AI


def test_gemini_failure_keeps_the_python_text_and_drops_the_pending_note(monkeypatch):
    _fake_env(monkeypatch, "x", fail=True)
    tg = FakeBot(); msg = Chart2(tg)
    run(botmod.run_request(_update(msg, tg), botmod.Request("BTC/USDT", "4h")))
    assert tg.edits[-1][1] == "পাইথন হিসাব"


class Chart(FakeMessage):
    def __init__(self):
        super().__init__(None); self.media = []; self.photos = 0
    async def edit_media(self, media, reply_markup=None): self.media.append(media)
    async def reply_photo(self, **kw): self.photos += 1


def test_a_newer_tap_discards_the_stale_ai_text(monkeypatch):
    _fake_env(monkeypatch, "পুরনো ৪H ব্যাখ্যা", ai_delay=0.2)
    tg = FakeBot(); chart = Chart(); chart._bot = tg
    chart.chat = SimpleNamespace(send_action=lambda *a, **k: asyncio.sleep(0))
    botmod.remember_analysis_text(7, 100, [201])
    async def body():
        first = asyncio.create_task(botmod.run_request(_update(chart, tg), botmod.Request("BTC/USDT", "4h"), edit_target=chart))
        await asyncio.sleep(0.05)                                          # first tap: chart refreshed, AI text still pending
        assert (7, 100) in botmod.ANALYSIS_AI and not botmod.ANALYSIS_BUSY
        _fake_env(monkeypatch, "নতুন 1H ব্যাখ্যা", ai_delay=0.05)
        await botmod.run_request(_update(chart, tg), botmod.Request("BTC/USDT", "1h"), edit_target=chart)
        await first
    run(body())
    texts = [t for _, t in tg.edits]
    assert "নতুন 1H ব্যাখ্যা" in texts and "পুরনো ৪H ব্যাখ্যা" not in texts
    assert not botmod.ANALYSIS_AI
