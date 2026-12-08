"""Auto-delete for the bot's own system notices (admin alerts such as "Gemini quota exhausted").

Every notice is recorded in PostgreSQL together with the time it should disappear; a repeating job removes the ones that
are due. Because the schedule lives in the database, pending deletions survive bot restarts and redeploys.

Only messages that are explicitly tracked are ever deleted. Menus, analysis reports and approval requests are not touched.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Callable

log = logging.getLogger("crypto_analyst.cleanup")

DEFAULT_TTL_HOURS = 3.0          # how long a notice stays before it is deleted (env NOTICE_TTL_HOURS, 0 = never delete)
MAX_ATTEMPTS = 5                 # network/flood errors are retried this many sweeps, then the row is dropped
SWEEP_BATCH = 200

SCHEMA = """
CREATE TABLE IF NOT EXISTS bot_notice_cleanup(
  chat_id BIGINT NOT NULL, message_id BIGINT NOT NULL,
  delete_at TIMESTAMPTZ NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(chat_id, message_id));
CREATE INDEX IF NOT EXISTS bot_notice_cleanup_due ON bot_notice_cleanup(delete_at);
"""


def notice_ttl_seconds() -> float:
    """Lifetime of a notice in seconds, read on every call so a changed env value applies without code changes."""
    raw = os.getenv("NOTICE_TTL_HOURS", "").strip()
    try: hours = float(raw) if raw else DEFAULT_TTL_HOURS
    except ValueError:
        log.warning("NOTICE_TTL_HOURS=%r is not a number; using %s", raw, DEFAULT_TTL_HOURS)
        hours = DEFAULT_TTL_HOURS
    return max(hours, 0.0) * 3600.0


class NoticeCleaner:
    def __init__(self) -> None:
        self.get_db: Callable[[], Any] = lambda: None
        self._ready_pool: Any = None

    def configure(self, *, get_db: Callable[[], Any]) -> None:
        self.get_db = get_db

    async def _pool(self) -> Any:
        pool = self.get_db()
        if pool is None: return None
        if self._ready_pool is not pool:
            await pool.execute(SCHEMA)
            self._ready_pool = pool
        return pool

    async def track(self, chat_id: int, message_id: int, ttl_seconds: float | None = None) -> bool:
        """Schedule one message for deletion. Never raises: a cleanup problem must not break the alert that was just sent."""
        try:
            ttl = notice_ttl_seconds() if ttl_seconds is None else ttl_seconds
            if ttl <= 0: return False
            pool = await self._pool()
            if pool is None: return False
            await pool.execute(
                "INSERT INTO bot_notice_cleanup(chat_id,message_id,delete_at) VALUES($1,$2,NOW() + make_interval(secs => $3)) "
                "ON CONFLICT (chat_id,message_id) DO UPDATE SET delete_at=EXCLUDED.delete_at, attempts=0",
                int(chat_id), int(message_id), float(ttl))
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not schedule notice deletion: %s", exc)
            return False

    async def track_message(self, message: Any, ttl_seconds: float | None = None) -> bool:
        """Schedule a message returned by ``send_message`` (anything without ids is ignored)."""
        chat_id = getattr(message, "chat_id", None)
        message_id = getattr(message, "message_id", None)
        if chat_id is None or message_id is None: return False
        return await self.track(chat_id, message_id, ttl_seconds)

    async def sweep(self, bot: Any, batch: int = SWEEP_BATCH) -> int:
        """Delete every notice that is due. Returns how many rows were finished (deleted or given up on)."""
        from telegram.error import BadRequest, Forbidden, RetryAfter
        pool = await self._pool()
        if pool is None: return 0
        rows = await pool.fetch("SELECT chat_id,message_id,attempts FROM bot_notice_cleanup WHERE delete_at<=NOW() "
                                "ORDER BY delete_at LIMIT $1", batch)
        finished = 0
        for row in rows:
            chat_id, message_id = row["chat_id"], row["message_id"]
            try:
                await bot.delete_message(chat_id, message_id)
            except RetryAfter as exc:
                log.info("Notice cleanup paused by Telegram flood control for %ss", getattr(exc, "retry_after", "?"))
                break                                       # the rest stay due and go in the next sweep
            except (BadRequest, Forbidden) as exc:
                # Already deleted by hand, older than Telegram allows, or the admin blocked the bot: nothing more to do.
                log.debug("Notice %s/%s cannot be deleted (%s); dropping it", chat_id, message_id, exc)
            except Exception as exc:  # noqa: BLE001 - network hiccup: try again on the next sweep
                attempts = int(row["attempts"]) + 1
                if attempts < MAX_ATTEMPTS:
                    await pool.execute("UPDATE bot_notice_cleanup SET attempts=$3 WHERE chat_id=$1 AND message_id=$2",
                                       chat_id, message_id, attempts)
                    log.warning("Notice %s/%s delete failed (%s); attempt %d", chat_id, message_id, exc, attempts)
                    continue
                log.warning("Notice %s/%s delete failed %d times; giving up", chat_id, message_id, attempts)
            await pool.execute("DELETE FROM bot_notice_cleanup WHERE chat_id=$1 AND message_id=$2", chat_id, message_id)
            finished += 1
            await asyncio.sleep(0.05)                       # stay well below Telegram's per-chat rate limits
        if finished: log.info("Notice cleanup: removed %d message(s)", finished)
        return finished


CLEANER = NoticeCleaner()


async def cleanup_job(context: Any) -> None:
    """Repeating job (see bot.py post_init)."""
    await CLEANER.sweep(context.bot)
