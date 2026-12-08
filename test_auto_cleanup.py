"""Auto-delete of the bot's menu/notice messages in admin chats.

Logic, timers and the Bot subclass run everywhere. The database scenarios need PostgreSQL: set HUB_TEST_DATABASE_URL
(CI does) or they are skipped.
"""
import asyncio
import json
import os
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest, NetworkError, RetryAfter

import auto_cleanup
import bot as botmod
from auto_cleanup import EPHEMERAL, NoticeCleaner, ephemeral, ephemeral_when, message_ttl_seconds, persistent
from hub_core import HubRuntime

DB_URL = os.getenv("HUB_TEST_DATABASE_URL", "")
needs_db = pytest.mark.skipif(not DB_URL, reason="HUB_TEST_DATABASE_URL not set")


def run(coro): return asyncio.run(coro)


def test_ttl_default_env_and_off(monkeypatch):
    monkeypatch.delenv("ADMIN_MESSAGE_TTL_SECONDS", raising=False)
    assert message_ttl_seconds() == 10
    monkeypatch.setenv("ADMIN_MESSAGE_TTL_SECONDS", "30")
    assert message_ttl_seconds() == 30
    monkeypatch.setenv("ADMIN_MESSAGE_TTL_SECONDS", "0")
    assert message_ttl_seconds() == 0
    monkeypatch.setenv("ADMIN_MESSAGE_TTL_SECONDS", "abc")          # a typo must not switch cleanup off or crash
    assert message_ttl_seconds() == 10


def test_track_without_database_or_bot_is_a_noop():
    cleaner = NoticeCleaner()
    assert run(cleaner.track(1, 2)) is False
    assert run(cleaner.track_message(None)) is False


def test_only_admin_private_chats_count():
    cleaner = NoticeCleaner(); cleaner.configure(get_db=lambda: None, admin_ids={42})
    assert cleaner.is_admin_chat(42)
    assert not cleaner.is_admin_chat(43)                            # another user
    assert not cleaner.is_admin_chat(-1001234567890)               # a channel
    assert not cleaner.is_admin_chat(-42)                          # a group
    assert not cleaner.is_admin_chat("@mychannel")


def test_ephemeral_decorators_set_and_restore_the_flag():
    seen = []

    @ephemeral
    async def menu(update): seen.append(EPHEMERAL.get())

    @ephemeral_when(lambda update: update == "menu-button")
    async def callback(update):
        seen.append(EPHEMERAL.get())
        with persistent(): seen.append(EPHEMERAL.get())            # e.g. a notice that must stay
        seen.append(EPHEMERAL.get())

    async def body():
        await menu(None); await callback("menu-button"); await callback("analyse-button")
        seen.append(EPHEMERAL.get())
    run(body())
    # menu: [on]; menu button: [on, kept inside persistent(), on again]; analysis button: [off, off, off]; afterwards off
    assert seen == [True, True, False, True, False, False, False, False]


def test_menu_callback_classification():
    def upd(data): return SimpleNamespace(callback_query=SimpleNamespace(data=data))
    for data in ("guidehome", "guide|risk", "gitem|position", "settings", "set|language|en", "myplan", "subscriptions", "sub|pro30",
                 "adminhome", "admuser|7", "admacc|3"):
        assert botmod.is_menu_callback(upd(data)), data
    for data in ("an|BTC|4h", "rg|BTC|30", "pf|buy", "pine|BTC|4h", "hi|BTC|4h", "al|BTC|4h", "lvdel|3", "subreq|pro30", "trial", "scanpage|4h|1"):
        assert not botmod.is_menu_callback(upd(data)), data
    assert not botmod.is_menu_callback(SimpleNamespace(callback_query=None))


class FakeBot:
    def __init__(self, errors=None):
        self.deleted, self.errors, self.sent = [], errors or {}, []

    async def delete_message(self, chat_id, message_id):
        err = self.errors.get(message_id)
        if err: raise err
        self.deleted.append((chat_id, message_id))

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))
        return SimpleNamespace(chat_id=chat_id, message_id=1000 + len(self.sent))


def test_timer_deletes_on_time_and_edit_restarts_it():
    async def body():
        cleaner, bot = NoticeCleaner(), FakeBot()
        await cleaner.track(5, 1, ttl_seconds=0.3, bot=bot)
        await asyncio.sleep(0.15)
        await cleaner.track(5, 1, ttl_seconds=0.3, bot=bot)          # the menu was edited (a button was tapped): timer restarts
        await asyncio.sleep(0.2)
        assert bot.deleted == []                                     # 0.35s after the first schedule, still alive
        await asyncio.sleep(0.25)
        assert bot.deleted == [(5, 1)]                               # deleted once, 0.3s after the last use
        assert cleaner._timers == {}
    run(body())


def test_bot_subclass_schedules_only_ephemeral_messages_to_admins(monkeypatch):
    from telegram.ext import ExtBot
    Bot = auto_cleanup.make_bot_class()
    cleaner = NoticeCleaner(); cleaner.configure(get_db=lambda: None, admin_ids={42})
    monkeypatch.setattr(auto_cleanup, "CLEANER", cleaner)
    monkeypatch.setenv("ADMIN_MESSAGE_TTL_SECONDS", "0.1")
    counter = iter(range(1, 100))

    async def fake_send(self, chat_id, *a, **kw): return SimpleNamespace(chat_id=chat_id, message_id=next(counter))
    async def fake_edit(self, *a, **kw): return SimpleNamespace(chat_id=kw["chat_id"], message_id=kw["message_id"])
    monkeypatch.setattr(ExtBot, "send_message", fake_send)
    monkeypatch.setattr(ExtBot, "edit_message_text", fake_edit)
    deleted = []
    async def fake_delete(self, chat_id, message_id): deleted.append((chat_id, message_id))
    monkeypatch.setattr(ExtBot, "delete_message", fake_delete)

    async def body():
        bot = Bot("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
        await bot.send_message(42, "analysis report")                 # not inside an ephemeral handler: stays
        async def menu():
            await bot.send_message(42, "guide page")                  # admin private chat: expires  (id 2)
            await bot.send_message(77, "guide page")                  # another user: stays
            await bot.send_message(-1001234567890, "channel post")    # channel: stays
            with persistent(): await bot.send_message(42, "critical") # explicitly kept
            await bot.edit_message_text("tapped", chat_id=42, message_id=2)
        await ephemeral(menu)()
        await asyncio.sleep(0.4)
        assert deleted == [(42, 2)]
    run(body())


def test_application_builds_with_the_custom_bot():
    from telegram.ext import ApplicationBuilder
    from telegram.request import HTTPXRequest
    bot = auto_cleanup.make_bot_class()(token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
                                        request=HTTPXRequest(connection_pool_size=256, connect_timeout=20, read_timeout=60, write_timeout=60),
                                        get_updates_request=HTTPXRequest(connection_pool_size=1))
    app = ApplicationBuilder().bot(bot).concurrent_updates(6).build()
    assert app.bot is bot and type(bot).__name__ == "AutoDeleteBot"


def test_real_dispatch_deletes_a_menu_after_the_ttl_and_keeps_a_report(monkeypatch):
    """Whole path through python-telegram-bot: update -> handler -> reply_text -> API call -> timer -> deleteMessage."""
    from telegram import Update
    from telegram.ext import ApplicationBuilder, CommandHandler
    from telegram.request import BaseRequest

    class FakeTelegram(BaseRequest):
        def __init__(self): self.calls, self.next_id = [], 100
        @property
        def read_timeout(self): return 5
        async def initialize(self): pass
        async def shutdown(self): pass
        async def do_request(self, url, method, request_data=None, **kwargs):
            endpoint, data = url.rsplit("/", 1)[-1], (request_data.json_parameters if request_data else {})
            self.calls.append((endpoint, dict(data)))
            if endpoint == "getMe": result = {"id": 1, "is_bot": True, "first_name": "bot", "username": "bot"}
            elif endpoint == "sendMessage":
                self.next_id += 1
                result = {"message_id": self.next_id, "date": 0, "chat": {"id": int(data["chat_id"]), "type": "private"}, "text": data["text"]}
            else: result = True
            return 200, json.dumps({"ok": True, "result": result}).encode()

    cleaner = NoticeCleaner(); cleaner.configure(get_db=lambda: None, admin_ids={42})
    monkeypatch.setattr(auto_cleanup, "CLEANER", cleaner)
    monkeypatch.setenv("ADMIN_MESSAGE_TTL_SECONDS", "0.2")

    async def guide(update, context): await update.effective_message.reply_text("guide page")
    async def report(update, context): await update.effective_message.reply_text("analysis report")

    def command(chat_id, name, update_id):
        return {"update_id": update_id, "message": {"message_id": update_id, "date": 0, "chat": {"id": chat_id, "type": "private"},
                "from": {"id": chat_id, "is_bot": False, "first_name": "x"}, "text": "/" + name,
                "entities": [{"type": "bot_command", "offset": 0, "length": len(name) + 1}]}}

    async def body():
        fake = FakeTelegram()
        bot = auto_cleanup.make_bot_class()(token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", request=fake, get_updates_request=fake)
        app = ApplicationBuilder().bot(bot).concurrent_updates(True).build()
        app.add_handler(CommandHandler("guide", ephemeral(guide)))
        app.add_handler(CommandHandler("report", report))
        await app.initialize()
        try:
            for chat_id, name, uid in ((42, "guide", 1), (42, "report", 2), (77, "guide", 3)):    # 77 is a normal user, not an admin
                await app.process_update(Update.de_json(command(chat_id, name, uid), bot))
            await asyncio.sleep(0.6)
            sent = {(d["chat_id"], d["text"]) for e, d in fake.calls if e == "sendMessage"}
            assert sent == {("42", "guide page"), ("42", "analysis report"), ("77", "guide page")}
            deleted = [d for e, d in fake.calls if e == "deleteMessage"]
            # the admin's guide page (101) and the admin's own /guide command (1); the report, its command and the other user's menu stay
            assert sorted(d["message_id"] for d in deleted) == ["1", "101"] and {d["chat_id"] for d in deleted} == {"42"}
        finally:
            await app.shutdown()
    run(body())


async def with_cleaner(body):
    import asyncpg
    pool = await asyncpg.create_pool(DB_URL, min_size=1, max_size=2)
    try:
        cleaner = NoticeCleaner()
        cleaner.configure(get_db=lambda: pool)
        await pool.execute(auto_cleanup.SCHEMA)
        await pool.execute("DELETE FROM bot_notice_cleanup")
        await body(cleaner, pool)
    finally:
        await pool.execute("DELETE FROM bot_notice_cleanup")
        await pool.close()


async def remaining(pool):
    return {(r["chat_id"], r["message_id"]) for r in await pool.fetch("SELECT chat_id,message_id FROM bot_notice_cleanup")}


@needs_db
def test_only_due_notices_are_deleted():
    async def body(cleaner, pool):
        bot = FakeBot()
        assert await cleaner.track(7, 1, ttl_seconds=0.05)          # due almost immediately
        assert await cleaner.track(7, 2, ttl_seconds=3 * 3600)       # still in the future
        assert await cleaner.sweep(bot) == 0                          # nothing due yet
        await asyncio.sleep(0.2)
        assert await cleaner.sweep(bot) == 1
        assert bot.deleted == [(7, 1)]
        assert await remaining(pool) == {(7, 2)}
    run(with_cleaner(body))


@needs_db
def test_deletion_survives_a_restart():
    async def body(cleaner, pool):
        await cleaner.track(7, 5, ttl_seconds=0.05)
        await asyncio.sleep(0.2)
        fresh = NoticeCleaner(); fresh.configure(get_db=lambda: pool)     # a new process knows the schedule from the database
        bot = FakeBot()
        assert await fresh.sweep(bot) == 1 and bot.deleted == [(7, 5)]
    run(with_cleaner(body))


@needs_db
def test_already_deleted_or_blocked_rows_are_dropped_and_network_errors_retried():
    async def body(cleaner, pool):
        for mid in (1, 2, 3):
            await cleaner.track(9, mid, ttl_seconds=0.05)
        await asyncio.sleep(0.2)
        bot = FakeBot(errors={1: BadRequest("Message to delete not found"), 2: NetworkError("boom")})
        assert await cleaner.sweep(bot) == 2                          # 1 dropped, 3 deleted, 2 kept for a retry
        assert bot.deleted == [(9, 3)]
        assert await remaining(pool) == {(9, 2)}
        for _ in range(auto_cleanup.MAX_ATTEMPTS):                    # keeps failing: given up after MAX_ATTEMPTS sweeps
            await cleaner.sweep(bot)
        assert await remaining(pool) == set()
    run(with_cleaner(body))


@needs_db
def test_flood_control_pauses_the_sweep_without_losing_rows():
    async def body(cleaner, pool):
        await cleaner.track(9, 1, ttl_seconds=0.05); await cleaner.track(9, 2, ttl_seconds=0.05)
        await asyncio.sleep(0.2)
        assert await cleaner.sweep(FakeBot(errors={1: RetryAfter(30)})) == 0
        assert await remaining(pool) == {(9, 1), (9, 2)}
    run(with_cleaner(body))


@needs_db
def test_ttl_zero_keeps_messages(monkeypatch):
    monkeypatch.setenv("ADMIN_MESSAGE_TTL_SECONDS", "0")
    async def body(cleaner, pool):
        assert await cleaner.track(1, 1) is False
        assert await remaining(pool) == set()
    run(with_cleaner(body))


@needs_db
def test_hub_notify_admins_schedules_deletion_and_can_opt_out(monkeypatch):
    async def body(cleaner, pool):
        import hub_core
        monkeypatch.setattr(hub_core, "CLEANER", cleaner)
        hub = HubRuntime()
        hub.bot, hub.admin_ids = FakeBot(), {42}
        await hub.notify_admins("<b>Gemini quota exhausted</b>", key="gem-quota", every=3 * 3600, gemini_button=True)
        assert await remaining(pool) == {(42, 1001)}
        await hub.notify_admins("<b>Channel connection lost</b>", auto_delete=False)   # critical one-time alert stays
        assert await remaining(pool) == {(42, 1001)}
        await hub.notify_admins("<b>Gemini quota exhausted</b>", key="gem-quota", every=3 * 3600)   # throttled: nothing new
        assert len(hub.bot.sent) == 2 and await remaining(pool) == {(42, 1001)}
    run(with_cleaner(body))
