"""Auto-delete of admin notices.

The TTL parsing runs everywhere. The scenario tests need PostgreSQL: set HUB_TEST_DATABASE_URL (CI does) or they are skipped.
"""
import asyncio
import os
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest, NetworkError, RetryAfter

import auto_cleanup
from auto_cleanup import NoticeCleaner, notice_ttl_seconds
from hub_core import HubRuntime

DB_URL = os.getenv("HUB_TEST_DATABASE_URL", "")
needs_db = pytest.mark.skipif(not DB_URL, reason="HUB_TEST_DATABASE_URL not set")


def run(coro): return asyncio.run(coro)


def test_ttl_default_env_and_off(monkeypatch):
    monkeypatch.delenv("NOTICE_TTL_HOURS", raising=False)
    assert notice_ttl_seconds() == 3 * 3600
    monkeypatch.setenv("NOTICE_TTL_HOURS", "5")
    assert notice_ttl_seconds() == 5 * 3600
    monkeypatch.setenv("NOTICE_TTL_HOURS", "0.5")
    assert notice_ttl_seconds() == 1800
    monkeypatch.setenv("NOTICE_TTL_HOURS", "0")
    assert notice_ttl_seconds() == 0
    monkeypatch.setenv("NOTICE_TTL_HOURS", "abc")          # a typo must not switch cleanup off or crash
    assert notice_ttl_seconds() == 3 * 3600


def test_track_without_database_is_a_noop():
    cleaner = NoticeCleaner()
    assert run(cleaner.track(1, 2)) is False
    assert run(cleaner.track_message(None)) is False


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
    monkeypatch.setenv("NOTICE_TTL_HOURS", "0")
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
