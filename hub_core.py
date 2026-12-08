"""Channel Hub core: storage, Gemini key manager, channel posting helpers.

The hub publishes automatic posts (news, price milestones, flash-crash alerts, economic events, morning
digest, US market-open heatmap) to ONE Telegram channel that an admin connects from the /channel menu.
Everything the hub needs from bot.py is injected through ``HUB.configure(...)`` so these modules never
import bot.py (no circular import) and can be unit-tested on their own.
"""
from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut

from auto_cleanup import CLEANER, persistent

log = logging.getLogger("crypto_analyst.hub")

BD_TZ = timezone(timedelta(hours=6))      # Bangladesh has no DST
BN_DIGITS = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")
BD_MONTHS = {1: "জানুয়ারি", 2: "ফেব্রুয়ারি", 3: "মার্চ", 4: "এপ্রিল", 5: "মে", 6: "জুন", 7: "জুলাই", 8: "আগস্ট",
             9: "সেপ্টেম্বর", 10: "অক্টোবর", 11: "নভেম্বর", 12: "ডিসেম্বর"}

# Admin-editable settings and their defaults (stored in hub_kv as "s:<name>").
DEFAULTS: dict[str, str] = {
    "follow_url": "https://t.me/tmcryptoupdate",     # target of the "Follow: CRYPTO UPDATE" footer
    "follow_label": "CRYPTO UPDATE",
    "alert_link_url": "https://t.me/tmmusa73",       # target of the @btc_price style tag on price alerts
    "digest_hour": "9",                              # Dhaka hour of the morning digest (window: hour..11:59)
    "quiet_enabled": "0",                            # news pauses inside the quiet window (everything else keeps running)
    "quiet_start": "23:00",
    "quiet_end": "06:00",
    "card_number": "live",                           # big number on the price card: "live" price or crossed "milestone"
    "us_market_days": "monday",                      # "monday" or "weekdays"
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS hub_kv(
  key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
CREATE TABLE IF NOT EXISTS hub_coins(
  symbol TEXT PRIMARY KEY, step DOUBLE PRECISION NOT NULL CHECK(step > 0), flash_limit DOUBLE PRECISION,
  last_milestone DOUBLE PRECISION, last_price DOUBLE PRECISION, updated_at TIMESTAMPTZ);
CREATE TABLE IF NOT EXISTS hub_milestone_alerts(
  symbol TEXT NOT NULL, milestone DOUBLE PRECISION NOT NULL, alerted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  PRIMARY KEY(symbol, milestone));
CREATE TABLE IF NOT EXISTS hub_posted_items(
  id BIGSERIAL PRIMARY KEY, link_hash TEXT UNIQUE NOT NULL, link TEXT NOT NULL, headline_bn TEXT NOT NULL,
  source TEXT, posted BOOLEAN NOT NULL DEFAULT TRUE, title_orig TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
CREATE TABLE IF NOT EXISTS hub_events(
  event_key TEXT PRIMARY KEY, name TEXT NOT NULL, event_time_utc BIGINT NOT NULL, stage INTEGER NOT NULL DEFAULT 0,
  pinned_msg_id BIGINT, pre_msg TEXT, pre_prices TEXT, forecast TEXT NOT NULL DEFAULT '',
  previous TEXT NOT NULL DEFAULT '', actual TEXT NOT NULL DEFAULT '', currency TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS hub_natural_posts(
  message_id BIGINT PRIMARY KEY, posted_at DOUBLE PRECISION NOT NULL, link TEXT NOT NULL DEFAULT '',
  deleted BOOLEAN NOT NULL DEFAULT FALSE, attempts INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS hub_market_posts(
  message_id BIGINT PRIMARY KEY, posted_at DOUBLE PRECISION NOT NULL, day TEXT NOT NULL, pinned BOOLEAN NOT NULL DEFAULT FALSE);
CREATE INDEX IF NOT EXISTS hub_posted_items_recent ON hub_posted_items(id DESC) WHERE posted;
"""

DEFAULT_COINS = (("BTC/USDT", 500.0, -5.0), ("ETH/USDT", 50.0, -7.0))   # symbol, milestone step ($), flash-drop limit (%)


# ---------------------------------------------------------------- small formatting helpers
def esc(text: Any) -> str:
    return html.escape(str(text), quote=True)


def bn_num(value: Any) -> str:
    return str(value).translate(BN_DIGITS)


def bd_clock(hour: int, minute: int) -> str:
    part = ("রাত" if hour < 5 else "সকাল" if hour < 12 else "দুপুর" if hour < 15 else "বিকাল" if hour < 18
            else "সন্ধ্যা" if hour < 21 else "রাত")
    return f"{part} {bn_num(hour % 12 or 12)}:{bn_num(f'{minute:02d}')}"


def bd_time_str(epoch: float) -> str:
    """'০২ অক্টোবর ২০২৬, সন্ধ্যা ৬:৩০' in Bangladesh time."""
    dt = datetime.fromtimestamp(int(epoch), tz=timezone.utc).astimezone(BD_TZ)
    return f"{bn_num(f'{dt.day:02d}')} {BD_MONTHS[dt.month]} {bn_num(dt.year)}, {bd_clock(dt.hour, dt.minute)}"


def day_label(day) -> str:
    return f"{bn_num(day.day)} {BD_MONTHS[day.month]} {bn_num(day.year)}"


def parse_hhmm(text: str) -> tuple[int, int] | None:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", text or "")
    if not m: return None
    hour, minute = int(m.group(1)), int(m.group(2))
    return (hour, minute) if 0 <= hour <= 23 and 0 <= minute <= 59 else None


def in_window(now_minutes: int, start: tuple[int, int], end: tuple[int, int]) -> bool:
    """True when ``now_minutes`` (minutes since midnight) lies in [start, end); the window may wrap midnight."""
    a, b = start[0] * 60 + start[1], end[0] * 60 + end[1]
    if a == b: return False
    return a <= now_minutes < b if a < b else (now_minutes >= a or now_minutes < b)


def mask_key(key: str) -> str:
    key = key.strip()
    if len(key) <= 10: return "••••"
    return f"{key[:4]}…{key[-4:]}"


# ---------------------------------------------------------------- storage
class HubStore:
    """Thin asyncpg wrapper: a key/value table for settings + state, plus pass-through queries."""

    def __init__(self, pool: Any) -> None:
        self.pool = pool

    async def init(self) -> None:
        await self.pool.execute(SCHEMA)
        for symbol, step, flash in DEFAULT_COINS:
            await self.pool.execute("INSERT INTO hub_coins(symbol,step,flash_limit) VALUES($1,$2,$3) ON CONFLICT DO NOTHING",
                                    symbol, step, flash)

    async def fetch(self, sql: str, *args: Any) -> list[Any]: return await self.pool.fetch(sql, *args)
    async def fetchrow(self, sql: str, *args: Any) -> Any: return await self.pool.fetchrow(sql, *args)
    async def fetchval(self, sql: str, *args: Any) -> Any: return await self.pool.fetchval(sql, *args)
    async def execute(self, sql: str, *args: Any) -> str: return await self.pool.execute(sql, *args)

    # settings ("s:" namespace)
    async def get(self, name: str, default: str | None = None) -> str | None:
        value = await self.pool.fetchval("SELECT value FROM hub_kv WHERE key=$1", f"s:{name}")
        return value if value is not None else DEFAULTS.get(name, default)

    async def put(self, name: str, value: str | None) -> None:
        if value is None: await self.pool.execute("DELETE FROM hub_kv WHERE key=$1", f"s:{name}")
        else: await self._upsert(f"s:{name}", value)

    # state / one-shot claims ("m:" namespace)
    async def meta_get(self, name: str) -> str | None:
        return await self.pool.fetchval("SELECT value FROM hub_kv WHERE key=$1", f"m:{name}")

    async def meta_put(self, name: str, value: str) -> None:
        await self._upsert(f"m:{name}", value)

    async def claim(self, name: str, value: str = "1") -> bool:
        """Atomically take a once-per-day style slot. True only for the caller that created it."""
        got = await self.pool.fetchval("INSERT INTO hub_kv(key,value) VALUES($1,$2) ON CONFLICT DO NOTHING RETURNING key", f"m:{name}", value)
        return got is not None

    async def release(self, name: str) -> None:
        await self.pool.execute("DELETE FROM hub_kv WHERE key=$1", f"m:{name}")

    async def cleanup_claims(self, days: int = 10) -> None:
        await self.pool.execute("DELETE FROM hub_kv WHERE key LIKE 'm:day:%' AND updated_at < NOW() - make_interval(days => $1)", days)

    async def _upsert(self, key: str, value: str) -> None:
        await self.pool.execute("INSERT INTO hub_kv(key,value,updated_at) VALUES($1,$2,NOW()) "
                                "ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value, updated_at=NOW()", key, value)


# ---------------------------------------------------------------- Gemini key manager
class GeminiUnavailable(Exception):
    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind


_KIND_RANK = {"auth": 5, "nokey": 5, "model": 4, "quota": 3, "overloaded": 2, "timeout": 1, "other": 0}


def classify_gemini_error(exc: BaseException) -> str:
    msg = str(exc).lower()
    if any(x in msg for x in ("401", "403", "api key", "api_key", "permission", "unauthenticated", "invalid argument: api")): return "auth"
    if any(x in msg for x in ("429", "quota", "resource exhausted", "resource_exhausted", "rate limit")): return "quota"
    if any(x in msg for x in ("503", "unavailable", "high demand", "overloaded")): return "overloaded"
    if any(x in msg for x in ("404", "not found", "not supported")): return "model"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or any(x in msg for x in ("timeout", "timed out", "deadline")): return "timeout"
    return "other"


FAILURE_TEXT = {
    "auth": "<b>Gemini API key rejected</b>\nThe key is invalid or lacks permission. News and event analysis are paused until a valid key is set.",
    "nokey": "<b>No Gemini API key configured</b>\nNews and event analysis are paused. Add a key to resume.",
    "quota": "<b>Gemini quota exhausted</b>\nNo working backup key was available, so analysis is paused. Add a backup key or wait for the quota to reset.",
    "model": "<b>Gemini model not found</b>\nCheck the HUB_GEMINI_MODEL and HUB_GEMINI_FALLBACK_MODEL variables.",
    "overloaded": "<b>Gemini is overloaded</b>\nRequests will be retried automatically.",
    "timeout": "<b>Gemini did not respond</b>\nRequests will be retried automatically.",
    "other": "<b>Gemini request failed</b>\nRequests will be retried automatically.",
}


class GeminiPool:
    """Main + backup Gemini key, with model fallback. Failing keys are skipped for a while instead of retried on every call."""

    def __init__(self, hub: "HubRuntime", primary_model: str, fallback_model: str, client_factory: Callable[[str], Any] | None = None) -> None:
        self.hub = hub
        self.models = [primary_model] + ([fallback_model] if fallback_model and fallback_model != primary_model else [])
        self._factory = client_factory or self._default_factory
        self._clients: dict[str, Any] = {}
        self._blocked: dict[str, tuple[float, str]] = {}     # key -> (until monotonic, kind)
        self.last_ok_label: str | None = None
        self.last_ok_at: float | None = None
        self.last_error: tuple[str, float] | None = None     # (kind, wall time)

    @staticmethod
    def _default_factory(key: str) -> Any:
        from google import genai
        return genai.Client(api_key=key)

    def _client(self, key: str) -> Any:
        if key not in self._clients: self._clients[key] = self._factory(key)
        return self._clients[key]

    def forget(self, key: str | None = None) -> None:
        """Called when a key is replaced: drop cached client and block-state."""
        if key is None: self._clients.clear(); self._blocked.clear()
        else: self._clients.pop(key, None); self._blocked.pop(key, None)

    async def keys(self) -> list[tuple[str, str]]:
        store = self.hub.store
        main = (await store.get("gemini_key") if store else None) or self.hub.env_gemini_key
        backup = (await store.get("gemini_backup_key") if store else None) or ""
        found = [("main", main.strip())] if main and main.strip() else []
        if backup.strip() and backup.strip() != (main or "").strip(): found.append(("backup", backup.strip()))
        return found

    async def generate(self, prompt: str, *, timeout: float = 60.0) -> str:
        keys = await self.keys()
        if not keys: await self._failed("nokey"); raise GeminiUnavailable("nokey")
        worst = "other"
        now = time.monotonic()
        usable = [(label, key) for label, key in keys if self._blocked.get(key, (0, ""))[0] <= now]
        for label, key in (usable or keys):          # if every key is blocked, still try them rather than give up silently
            client = self._client(key)
            for model in self.models:
                try:
                    resp = await asyncio.wait_for(client.aio.models.generate_content(model=model, contents=prompt), timeout)
                    text = (getattr(resp, "text", "") or "").strip()
                    if not text: raise ValueError("empty response")
                except Exception as exc:  # noqa: BLE001 - classified below
                    kind = classify_gemini_error(exc)
                    if _KIND_RANK[kind] > _KIND_RANK[worst]: worst = kind
                    log.warning("Gemini failed (key=%s model=%s kind=%s): %s", label, model, kind, str(exc)[:200])
                    if kind == "auth": self._blocked[key] = (time.monotonic() + 3600, kind); break
                    if kind == "quota": self._blocked[key] = (time.monotonic() + 600, kind)
                    continue
                self._blocked.pop(key, None)
                if label == "backup" and self.last_ok_label != "backup":
                    await self.hub.notify_admins("<b>Running on the backup Gemini key</b>\nThe primary key is not working. Check it in the Gemini API menu.", key="gem-backup", every=6 * 3600)
                self.last_ok_label, self.last_ok_at = label, time.time()
                return text
        await self._failed(worst)
        raise GeminiUnavailable(worst)

    async def _failed(self, kind: str) -> None:
        self.last_error = (kind, time.time())
        if kind in {"auth", "nokey", "quota", "model"}:
            await self.hub.notify_admins(FAILURE_TEXT[kind], key=f"gem-{kind}", every=3 * 3600, gemini_button=True)

    async def check_key(self, key: str, *, timeout: float = 30.0) -> tuple[bool, str]:
        """Validate a key before saving it. Returns (acceptable, kind). A valid key whose quota is used up is acceptable."""
        client = self._factory(key.strip())
        kind = "other"
        for model in self.models:
            try:
                resp = await asyncio.wait_for(client.aio.models.generate_content(model=model, contents="Reply with the single word: ok"), timeout)
                if (getattr(resp, "text", "") or "").strip(): return True, "ok"
                kind = "other"
            except Exception as exc:  # noqa: BLE001
                k = classify_gemini_error(exc)
                if _KIND_RANK[k] > _KIND_RANK[kind] or kind == "other": kind = k
                if k == "auth": return False, "auth"
        return kind == "quota", kind


# ---------------------------------------------------------------- channel posting
class ChannelLost(Exception):
    """The bot can no longer post to the configured channel (removed, demoted, channel deleted)."""


_LOST_MARKERS = ("chat not found", "bot was kicked", "bot is not a member", "not enough rights", "have no rights",
                 "need administrator rights", "chat_write_forbidden", "channel_private", "bot was blocked")


class Channel:
    """All posting goes through here so a lost channel is detected in one place."""

    def __init__(self, bot: Any, chat_id: int) -> None:
        self.bot, self.chat_id = bot, chat_id

    async def _call(self, fn: Callable[[], Awaitable[Any]]) -> Any:
        for attempt in range(2):
            try:
                return await fn()
            except RetryAfter as exc:
                if attempt: raise
                await asyncio.sleep(min(float(exc.retry_after) + 1, 30))
            except Forbidden as exc:
                raise ChannelLost(str(exc)) from exc
            except BadRequest as exc:
                if any(x in str(exc).lower() for x in _LOST_MARKERS): raise ChannelLost(str(exc)) from exc
                raise
        return None

    async def _safe(self, fn: Callable[[], Awaitable[Any]], what: str) -> Any:
        try:
            return await self._call(fn)
        except ChannelLost:
            raise
        except (TimedOut, NetworkError, BadRequest, TelegramError) as exc:
            log.warning("Channel %s failed: %s", what, exc)
            return None

    async def send_text(self, text: str, parse_mode: str | None = "HTML") -> int | None:
        msg = await self._safe(lambda: self.bot.send_message(self.chat_id, text, parse_mode=parse_mode, disable_web_page_preview=True), "send_text")
        return int(msg.message_id) if msg else None

    async def send_photo(self, photo: bytes, caption: str = "", parse_mode: str | None = "HTML", filename: str = "photo.png") -> int | None:
        import io
        def make() -> Awaitable[Any]:
            return self.bot.send_photo(self.chat_id, photo=io.BytesIO(photo), caption=caption or None, parse_mode=parse_mode, filename=filename)
        msg = await self._safe(make, "send_photo")
        return int(msg.message_id) if msg else None

    async def pin(self, message_id: int) -> bool:
        return bool(await self._safe(lambda: self.bot.pin_chat_message(self.chat_id, int(message_id), disable_notification=True), "pin"))

    async def unpin(self, message_id: int) -> bool:
        return bool(await self._safe(lambda: self.bot.unpin_chat_message(self.chat_id, int(message_id)), "unpin"))

    async def edit(self, message_id: int, text: str, parse_mode: str | None = "HTML") -> bool:
        return bool(await self._safe(lambda: self.bot.edit_message_text(text, chat_id=self.chat_id, message_id=int(message_id),
                                                                         parse_mode=parse_mode, disable_web_page_preview=True), "edit"))

    async def delete(self, message_id: int) -> bool:
        return bool(await self._safe(lambda: self.bot.delete_message(self.chat_id, int(message_id)), "delete"))


# ---------------------------------------------------------------- runtime (singleton wired up from bot.py)
@dataclass
class Footer:
    url: str
    label: str

    def html(self) -> str:
        return f'🔔 <b>Follow: <a href="{esc(self.url)}">{esc(self.label)}</a></b>'


class HubRuntime:
    def __init__(self) -> None:
        self.get_db: Callable[[], Any] = lambda: None
        self.exchange_pool: Callable[[], Any] = lambda: None
        self.make_card: Callable[..., Any] | None = None
        self.fetch_logo: Callable[[str], Awaitable[bytes | None]] | None = None
        self.admin_ids: set[int] = set()
        self.env_gemini_key = ""
        self.bot: Any = None
        self.store: HubStore | None = None
        self.gemini: GeminiPool | None = None
        self.started_at = datetime.now(timezone.utc)
        self._notified: dict[str, float] = {}
        self.last_post: dict[str, float] = {}      # feature -> wall time of the last successful post
        self.last_error: dict[str, tuple[str, float]] = {}

    def configure(self, *, get_db: Callable[[], Any], admin_ids: set[int], exchange_pool: Callable[[], Any],
                  make_card: Callable[..., Any], fetch_logo: Callable[[str], Awaitable[bytes | None]],
                  env_gemini_key: str, primary_model: str, fallback_model: str, client_factory: Callable[[str], Any] | None = None) -> None:
        self.get_db, self.admin_ids, self.exchange_pool = get_db, set(admin_ids), exchange_pool
        self.make_card, self.fetch_logo, self.env_gemini_key = make_card, fetch_logo, env_gemini_key
        self.gemini = GeminiPool(self, primary_model, fallback_model, client_factory)

    async def ensure_store(self) -> HubStore | None:
        db = self.get_db()
        if db is None: return None
        if self.store is None or self.store.pool is not db:
            store = HubStore(db)
            await store.init()
            self.store = store
        return self.store

    # ---- reporting
    def note_post(self, feature: str) -> None:
        self.last_post[feature] = time.time()
        self.last_error.pop(feature, None)

    def note_error(self, feature: str, message: str) -> None:
        self.last_error[feature] = (message[:200], time.time())

    async def notify_admins(self, text: str, *, key: str | None = None, every: float = 3600.0, gemini_button: bool = False,
                            reply_markup: Any = None, auto_delete: bool = True) -> None:
        """DM every admin (HTML text). ``key`` throttles repeats of the same kind of alert.

        The notice is deleted again after ADMIN_MESSAGE_TTL_SECONDS (see auto_cleanup); ``auto_delete=False`` keeps it."""
        if self.bot is None or not self.admin_ids: return
        now = time.time()
        if key:
            if now - self._notified.get(key, 0.0) < every: return
            self._notified[key] = now
        if gemini_button and reply_markup is None:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup
            reply_markup = InlineKeyboardMarkup([[InlineKeyboardButton("Open Gemini API settings", callback_data="hub|gem")]])
        for admin_id in self.admin_ids:
            try:
                with contextlib.nullcontext() if auto_delete else persistent():
                    sent = await self.bot.send_message(admin_id, text, reply_markup=reply_markup, parse_mode="HTML", disable_web_page_preview=True)
                if auto_delete: await CLEANER.track_message(sent)
            except Exception as exc:  # noqa: BLE001 - one blocked admin must not stop the rest
                log.warning("Hub notice to admin %s failed: %s", admin_id, exc)

    # ---- channel access
    async def active_chat_id(self) -> int | None:
        store = await self.ensure_store()
        if store is None: return None
        if await store.get("channel_status") != "active": return None
        raw = await store.get("channel_id")
        try: return int(raw) if raw else None
        except ValueError: return None

    async def channel(self) -> Channel | None:
        chat_id = await self.active_chat_id()
        if chat_id is None or self.bot is None: return None
        return Channel(self.bot, chat_id)

    async def mark_lost(self, reason: str) -> None:
        store = await self.ensure_store()
        if store is None: return
        if await store.get("channel_status") != "active": return
        await store.put("channel_status", "lost")
        log.warning("Hub channel lost: %s", reason)
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        title = esc(await store.get("channel_title") or await store.get("channel_username") or "channel")
        await self.notify_admins(f"<b>Channel connection lost</b>\n{title}: the bot can no longer post ({esc(reason[:120])}).\nRestore the bot's admin rights (Post Messages) and tap Verify. Posting is paused until then.",
                                 reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Verify channel", callback_data="hub|verify")]]), auto_delete=False)

    async def footer(self) -> Footer:
        store = await self.ensure_store()
        if store is None: return Footer(DEFAULTS["follow_url"], DEFAULTS["follow_label"])
        return Footer(await store.get("follow_url") or DEFAULTS["follow_url"], await store.get("follow_label") or DEFAULTS["follow_label"])


HUB = HubRuntime()
