"""Auto-delete for the bot's own messages in the admins' private chats.

What disappears (after ADMIN_MESSAGE_TTL_SECONDS, default 10):
  * menu, guide, help, settings and similar "no work" pages, marked with ``ephemeral`` (bot.py, hub_ui.py)
  * system notices sent to the admins (Gemini quota/key alerts, error reports), via ``CLEANER.track_message``
  * the admin's own command message that opened such a page (/start, /guide, /help ...): the bot deletes it as well,
    so the chat is left clean. Typed analysis requests ("btc 4h") are NOT touched: they have a result.
What never disappears: channel posts (channel chat ids are negative), other users' chats, analysis charts and reports,
price alerts, portfolio and payment messages.

How it works: a timer deletes the message on time. Every message is also recorded in PostgreSQL so a restart does not
leave it behind; a repeating sweep job (``cleanup_job``) removes whatever is overdue. A menu that is edited in place
(button taps) gets a fresh timer, so it only disappears after ADMIN_MESSAGE_TTL_SECONDS without use.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
from contextvars import ContextVar
from typing import Any, Callable, Iterator

log = logging.getLogger("crypto_analyst.cleanup")

DEFAULT_TTL_SECONDS = 10.0       # env ADMIN_MESSAGE_TTL_SECONDS (0 = never delete)
MAX_ATTEMPTS = 5                 # network errors are retried this many sweeps, then the row is dropped
SWEEP_BATCH = 200

SCHEMA = """
CREATE TABLE IF NOT EXISTS bot_notice_cleanup(
  chat_id BIGINT NOT NULL, message_id BIGINT NOT NULL,
  delete_at TIMESTAMPTZ NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(chat_id, message_id));
CREATE INDEX IF NOT EXISTS bot_notice_cleanup_due ON bot_notice_cleanup(delete_at);
"""

# True while a handler that is marked ``ephemeral`` runs: text messages it sends to an admin's private chat expire.
EPHEMERAL: ContextVar[bool] = ContextVar("ephemeral_admin_messages", default=False)


def message_ttl_seconds() -> float:
    """Lifetime of an admin-chat message in seconds, read on every call so a changed env value applies without code changes."""
    raw = os.getenv("ADMIN_MESSAGE_TTL_SECONDS", "").strip()
    try: seconds = float(raw) if raw else DEFAULT_TTL_SECONDS
    except ValueError:
        log.warning("ADMIN_MESSAGE_TTL_SECONDS=%r is not a number; using %s", raw, DEFAULT_TTL_SECONDS)
        seconds = DEFAULT_TTL_SECONDS
    return max(seconds, 0.0)


def _track_user_message(args: tuple[Any, ...]) -> None:
    """Schedule the admin's own command message (the update's ``message``, never a button tap) for deletion.
    Fire-and-forget and defensive: cleanup must never break the handler."""
    try:
        update = args[0] if args else None
        context = args[1] if len(args) > 1 else None
        message = getattr(update, "message", None)
        bot = getattr(context, "bot", None)
        if message is None or bot is None or not CLEANER.is_admin_chat(getattr(message, "chat_id", None)): return
        CLEANER.track_later(message, bot)
    except Exception as exc:  # noqa: BLE001
        log.debug("Could not schedule deletion of the user's message: %s", exc)


def ephemeral(handler: Callable[..., Any]) -> Callable[..., Any]:
    """Decorator for a handler (command, callback...) whose messages to an admin are menu/help style and should vanish.
    The admin's own command message that triggered it is removed too."""
    @functools.wraps(handler)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        _track_user_message(args)
        token = EPHEMERAL.set(True)
        try: return await handler(*args, **kwargs)
        finally: EPHEMERAL.reset(token)
    return wrapper


def ephemeral_when(is_menu: Callable[[Any], bool]) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Like ``ephemeral`` but only for updates where ``is_menu(update)`` is true (one callback handler serves many buttons)."""
    def decorate(handler: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(handler)
        async def wrapper(update: Any, *args: Any, **kwargs: Any) -> Any:
            try: menu = bool(is_menu(update))
            except Exception: menu = False  # noqa: BLE001 - a classification bug must never block the handler
            token = EPHEMERAL.set(menu) if menu else None
            if menu: _track_user_message((update, *args))
            try: return await handler(update, *args, **kwargs)
            finally:
                if token is not None: EPHEMERAL.reset(token)
        return wrapper
    return decorate


@contextlib.contextmanager
def persistent() -> Iterator[None]:
    """Messages sent inside this block are never auto-deleted, even from an ephemeral handler."""
    token = EPHEMERAL.set(False)
    try: yield
    finally: EPHEMERAL.reset(token)


class NoticeCleaner:
    def __init__(self) -> None:
        self.get_db: Callable[[], Any] = lambda: None
        self.admin_ids: set[int] = set()
        self._ready_pool: Any = None
        self._timers: dict[tuple[int, int], asyncio.Task[Any]] = {}
        self._background: set[asyncio.Task[Any]] = set()

    def configure(self, *, get_db: Callable[[], Any], admin_ids: set[int] | None = None) -> None:
        self.get_db = get_db
        if admin_ids is not None: self.admin_ids = {int(x) for x in admin_ids}

    def is_admin_chat(self, chat_id: Any) -> bool:
        """Only admins' private chats (positive ids). Channels and groups have negative ids and are never touched."""
        return isinstance(chat_id, int) and chat_id > 0 and chat_id in self.admin_ids

    async def _pool(self) -> Any:
        pool = self.get_db()
        if pool is None: return None
        if self._ready_pool is not pool:
            await pool.execute(SCHEMA)
            self._ready_pool = pool
        return pool

    # ---- scheduling
    async def track(self, chat_id: int, message_id: int, ttl_seconds: float | None = None, bot: Any = None) -> bool:
        """Schedule one message for deletion; scheduling it again restarts the timer. Never raises: a cleanup problem must not
        break the message that was just sent. With ``bot`` a timer deletes it on time; without, the sweep job does."""
        try:
            ttl = message_ttl_seconds() if ttl_seconds is None else ttl_seconds
            if ttl <= 0: return False
            key = (int(chat_id), int(message_id))
            old = self._timers.pop(key, None)
            if old is not None: old.cancel()
            if bot is not None: self._timers[key] = asyncio.get_running_loop().create_task(self._expire(bot, key, ttl))
            pool = await self._pool()
            if pool is None: return bot is not None
            await pool.execute(
                "INSERT INTO bot_notice_cleanup(chat_id,message_id,delete_at) VALUES($1,$2,NOW() + make_interval(secs => $3)) "
                "ON CONFLICT (chat_id,message_id) DO UPDATE SET delete_at=EXCLUDED.delete_at, attempts=0",
                key[0], key[1], float(ttl))
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not schedule message deletion: %s", exc)
            return False

    async def track_message(self, message: Any, ttl_seconds: float | None = None, bot: Any = None) -> bool:
        """Schedule a message returned by ``send_message`` (anything without ids is ignored)."""
        chat_id = getattr(message, "chat_id", None)
        message_id = getattr(message, "message_id", None)
        if chat_id is None or message_id is None: return False
        if bot is None:
            getter = getattr(message, "get_bot", None)
            try: bot = getter() if callable(getter) else None
            except Exception: bot = None  # noqa: BLE001
        return await self.track(chat_id, message_id, ttl_seconds, bot)

    def track_later(self, message: Any, bot: Any = None) -> None:
        """Fire-and-forget ``track_message``, so sending a menu never waits for the database."""
        task = asyncio.get_running_loop().create_task(self.track_message(message, None, bot))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    # ---- deleting
    async def _delete(self, bot: Any, chat_id: int, message_id: int) -> str:
        """'ok' deleted, 'gone' nothing more can be done (already deleted, too old, bot blocked), 'flood' or 'error' retry later."""
        from telegram.error import BadRequest, Forbidden, RetryAfter
        try:
            await bot.delete_message(chat_id, message_id)
            return "ok"
        except RetryAfter as exc:
            log.info("Message cleanup paused by Telegram flood control for %ss", getattr(exc, "retry_after", "?"))
            return "flood"
        except (BadRequest, Forbidden) as exc:
            log.debug("Message %s/%s cannot be deleted (%s); dropping it", chat_id, message_id, exc)
            return "gone"
        except Exception as exc:  # noqa: BLE001 - network hiccup
            log.warning("Message %s/%s delete failed: %s", chat_id, message_id, exc)
            return "error"

    async def _forget(self, chat_id: int, message_id: int) -> None:
        try:
            pool = self.get_db()
            if pool is not None: await pool.execute("DELETE FROM bot_notice_cleanup WHERE chat_id=$1 AND message_id=$2", chat_id, message_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not clear cleanup row %s/%s: %s", chat_id, message_id, exc)

    async def _expire(self, bot: Any, key: tuple[int, int], ttl: float) -> None:
        try:
            await asyncio.sleep(ttl)
            if await self._delete(bot, key[0], key[1]) in {"ok", "gone"}:
                await self._forget(*key)
            # 'flood' / 'error': the row stays and the sweep job retries
        finally:
            if self._timers.get(key) is asyncio.current_task(): self._timers.pop(key, None)

    async def sweep(self, bot: Any, batch: int = SWEEP_BATCH) -> int:
        """Delete every overdue message that has no live timer. Returns how many rows were finished (deleted or given up on)."""
        pool = await self._pool()
        if pool is None: return 0
        rows = await pool.fetch("SELECT chat_id,message_id,attempts FROM bot_notice_cleanup WHERE delete_at<=NOW() "
                                "ORDER BY delete_at LIMIT $1", batch)
        finished = 0
        for row in rows:
            chat_id, message_id = row["chat_id"], row["message_id"]
            if (chat_id, message_id) in self._timers: continue          # its timer is about to fire (or was just restarted)
            outcome = await self._delete(bot, chat_id, message_id)
            if outcome == "flood": break                                 # the rest stay due and go in the next sweep
            if outcome == "error":
                attempts = int(row["attempts"]) + 1
                if attempts < MAX_ATTEMPTS:
                    await pool.execute("UPDATE bot_notice_cleanup SET attempts=$3 WHERE chat_id=$1 AND message_id=$2", chat_id, message_id, attempts)
                    continue
                log.warning("Message %s/%s delete failed %d times; giving up", chat_id, message_id, attempts)
            await pool.execute("DELETE FROM bot_notice_cleanup WHERE chat_id=$1 AND message_id=$2", chat_id, message_id)
            finished += 1
            await asyncio.sleep(0.05)                                    # stay well below Telegram's per-chat rate limits
        if finished: log.info("Message cleanup: removed %d message(s)", finished)
        return finished


CLEANER = NoticeCleaner()


async def cleanup_job(context: Any) -> None:
    """Repeating safety-net job (see bot.py post_init): deletes what a restart or a network error left behind."""
    await CLEANER.sweep(context.bot)


def make_bot_class() -> type:
    """The Bot class bot.py uses: text messages sent (or edited) inside an ``ephemeral`` handler to an admin's private chat
    are scheduled for deletion. Everything else is sent exactly as before."""
    from telegram.ext import ExtBot

    class AutoDeleteBot(ExtBot):  # type: ignore[misc]
        async def send_message(self, chat_id: Any, *args: Any, **kwargs: Any) -> Any:
            message = await super().send_message(chat_id, *args, **kwargs)
            if EPHEMERAL.get() and CLEANER.is_admin_chat(chat_id): CLEANER.track_later(message, self)
            return message

        async def edit_message_text(self, *args: Any, **kwargs: Any) -> Any:
            result = await super().edit_message_text(*args, **kwargs)
            # editing a menu in place counts as use: the timer restarts. (Inline-message edits return True and are ignored.)
            if EPHEMERAL.get() and CLEANER.is_admin_chat(getattr(result, "chat_id", None)): CLEANER.track_later(result, self)
            return result

    return AutoDeleteBot
