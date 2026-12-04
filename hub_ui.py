"""Channel Hub admin menu (/channel): connect the channel, manage the Gemini keys, tweak settings, watch the channel.

Flow for a new channel: /channel -> Connect channel -> send the @username (or forward any post of a private channel) ->
the bot asks to be made a channel admin -> it notices by itself (or on Verify) and confirms.
All menu text is English; the channel posts themselves stay Bengali.
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Callable

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler, ChatMemberHandler, CommandHandler, ContextTypes, MessageHandler, filters

import hub_market
import hub_news
from hub_core import HUB, esc, mask_key, parse_hhmm

log = logging.getLogger("crypto_analyst.hub.ui")
PENDING_TTL = 600
FEATURES = "News, Price milestones, Flash crash, Economic events, Morning digest, US market heatmap"
FEATURE_LABELS = {"news": "News", "price": "Price milestones", "flash": "Flash crash", "event": "Economic events", "digest": "Morning digest",
                  "market": "US market heatmap"}
_ASCII = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


def btn(text: str, data: str) -> InlineKeyboardButton: return InlineKeyboardButton(text, callback_data=data)
def kb(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup: return InlineKeyboardMarkup(list(rows))
BACK_HOME = [btn("Back to Channel Hub", "hub|home")]


def ascii_digits(text: str) -> str: return (text or "").translate(_ASCII)


def ago(ts: float | None) -> str:
    if not ts: return "Never"
    s = max(0, int(time.time() - ts))
    if s < 60: return "Just now"
    if s < 3600: return f"{s // 60} min ago"
    if s < 86400: return f"{s // 3600} h ago"
    return f"{s // 86400} d ago"


def table(rows: list[tuple[str, str]], width: int = 13) -> str:
    """Aligned label/value rows in a monospace block."""
    return "<pre>" + "\n".join(f"{esc(k):<{width}}{esc(v)}" for k, v in rows) + "</pre>"


# ---------------------------------------------------------------- pure input parsers (unit-tested)
def parse_channel_ref(text: str) -> str | int | None:
    """'@name', 't.me/name', 'https://t.me/name' or a numeric -100… id -> value for get_chat; None if unusable."""
    raw = ascii_digits((text or "").strip())
    if re.fullmatch(r"-100\d{5,}", raw): return int(raw)
    m = re.fullmatch(r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,31})/?", raw) or re.fullmatch(r"@?([A-Za-z][A-Za-z0-9_]{3,31})", raw)
    return f"@{m.group(1)}" if m else None


def parse_coin_line(text: str) -> tuple[str, float, float | None] | None:
    """'SOL 5' / 'SOL 5 -8' / 'SOLUSDT 0.5' -> (base, step, flash_limit)."""
    parts = ascii_digits(text).replace(",", " ").split()
    if len(parts) not in (2, 3): return None
    base = re.sub(r"[^A-Za-z0-9]", "", parts[0]).upper()
    if base.endswith("USDT") and len(base) > 4: base = base[:-4]
    try:
        step = float(parts[1]); flash = float(parts[2]) if len(parts) == 3 else -8.0
    except ValueError: return None
    if not re.fullmatch(r"[A-Z0-9]{2,15}", base) or step <= 0 or not 0 > flash >= -90: return None
    return base, step, flash


def parse_flash(text: str) -> float | None | bool:
    """'-7' -> -7.0, 'off' -> None (disabled), junk -> False."""
    raw = ascii_digits(text).strip().lower()
    if raw in {"off", "বন্ধ", "0", "no"}: return None
    try: value = float(raw)
    except ValueError: return False
    value = -abs(value)
    return value if -90 <= value < 0 else False


def parse_window(text: str) -> tuple[str, str] | None:
    m = re.fullmatch(r"\s*(\d{1,2}:\d{2})\s*[-–to]+\s*(\d{1,2}:\d{2})\s*", ascii_digits(text))
    if not m or not parse_hhmm(m.group(1)) or not parse_hhmm(m.group(2)): return None
    return tuple(f"{h:02d}:{mi:02d}" for h, mi in (parse_hhmm(m.group(1)), parse_hhmm(m.group(2))))  # type: ignore[return-value]


def parse_url(text: str) -> str | None:
    raw = (text or "").strip()
    return raw if re.fullmatch(r"https?://[^\s<>\"']{4,200}", raw) else None


def looks_like_key(text: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_\-.]{20,120}", (text or "").strip()))


# ---------------------------------------------------------------- permissions
@dataclass
class Perms:
    is_admin: bool = False
    can_post: bool = False
    can_edit: bool = False
    can_delete: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool: return self.is_admin and self.can_post

    def warnings(self) -> list[str]:
        out = []
        if self.ok and not self.can_edit: out.append("Edit Messages is off: event alerts cannot be edited or pinned.")
        if self.ok and not self.can_delete: out.append("Delete Messages is off: old neutral news posts will not be cleaned up.")
        return out

    def line(self) -> str:
        if self.error: return "Could not be checked"
        if not self.is_admin: return "Bot is not a channel admin"
        have = [n for n, v in (("Post", self.can_post), ("Edit", self.can_edit), ("Delete", self.can_delete)) if v]
        missing = [n for n, v in (("Post", self.can_post), ("Edit", self.can_edit), ("Delete", self.can_delete)) if not v]
        return ", ".join(have) + (f"  (missing: {', '.join(missing)})" if missing else "")


async def check_permissions(bot: Any, chat_id: int) -> Perms:
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(chat_id, me.id)
    except TelegramError as exc:
        return Perms(error=str(exc))
    if member.status == "creator": return Perms(True, True, True, True)
    if member.status != "administrator": return Perms()
    return Perms(True, bool(getattr(member, "can_post_messages", False)), bool(getattr(member, "can_edit_messages", False)),
                 bool(getattr(member, "can_delete_messages", False)))


# ---------------------------------------------------------------- state helpers
def is_admin(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id in HUB.admin_ids)


async def channel_state(store: Any) -> dict[str, str | None]:
    return {k: await store.get(k) for k in ("channel_id", "channel_username", "channel_title", "channel_status")}


def channel_label(state: dict[str, str | None]) -> str:
    name = esc(state.get("channel_title") or state.get("channel_username") or "?")
    user = f" ({esc(state['channel_username'])})" if state.get("channel_username") else ""
    return f"<b>{name}</b>{user}"


async def reset_channel_tracking(store: Any) -> None:
    """Message ids and pins belong to the old channel: forget them when the channel changes."""
    await store.execute("UPDATE hub_natural_posts SET deleted=TRUE WHERE NOT deleted")
    await store.execute("UPDATE hub_market_posts SET pinned=FALSE WHERE pinned")
    await store.execute("UPDATE hub_events SET stage=3 WHERE stage IN (1,2)")


async def set_channel(store: Any, chat: Any) -> None:
    previous = await store.get("channel_id")
    if previous and str(chat.id) != previous: await reset_channel_tracking(store)
    await store.put("channel_id", str(chat.id))
    await store.put("channel_username", f"@{chat.username}" if getattr(chat, "username", None) else "")
    await store.put("channel_title", chat.title or "")
    await store.put("channel_status", "waiting")


async def activate(store: Any) -> None:
    from datetime import datetime, timezone
    await store.put("channel_status", "active")
    await store.put("channel_activated_at", datetime.now(timezone.utc).isoformat())


def success_text(state: dict[str, str | None], perms: Perms) -> str:
    lines = ["<b>Channel connected</b>", f"{channel_label(state)} is active. Publishing has started.", "",
             f"Enabled: {FEATURES}.", "", f"Permissions: {esc(perms.line())}"]
    return "\n".join(lines + [esc(w) for w in perms.warnings()])


async def verify_and_activate(bot: Any, store: Any) -> tuple[bool, str]:
    """Check the saved channel; activate on success. Returns (active, message to show)."""
    state = await channel_state(store)
    if not state["channel_id"]: return False, "Connect a channel first."
    perms = await check_permissions(bot, int(state["channel_id"]))
    if perms.ok:
        await activate(store)
        return True, success_text(state, perms)
    return False, (f"<b>Waiting for admin rights</b>\n{channel_label(state)}\nPermissions: {esc(perms.line())}\n\n" + await add_admin_instructions(bot, perms))


async def add_admin_instructions(bot: Any, perms: Perms | None = None) -> str:
    me = await bot.get_me()
    need = "" if perms is None or not perms.is_admin else "The bot is an admin, but Post Messages is off. Turn it on.\n\n"
    return (need + "<b>How to grant access</b>\n"
            "1. Open the channel, tap its name, then Administrators, then Add Administrator.\n"
            f"2. Search for <code>@{esc(me.username)}</code> and add it.\n"
            "3. Enable <b>Post Messages</b> (required), <b>Edit Messages</b> (event edits and pins) and <b>Delete Messages</b> (cleanup).\n"
            "4. Save. The bot detects the change by itself; if it does not, tap Verify below.")


# ---------------------------------------------------------------- screens
CHANNEL_STATUS = {"active": "Active", "waiting": "Awaiting admin rights", "lost": "Disconnected (publishing paused)"}


async def home_screen(store: Any, bot: Any = None) -> tuple[str, InlineKeyboardMarkup]:
    state = await channel_state(store)
    connected = bool(state["channel_id"])
    status = CHANNEL_STATUS.get(state["channel_status"] or "", "Not verified") if connected else "Not configured"
    perms_text = "Not applicable"
    if connected and bot is not None:
        perms_text = (await check_permissions(bot, int(state["channel_id"]))).line()
    stored_main, stored_backup = await store.get("gemini_key"), await store.get("gemini_backup_key")
    main_key = stored_main or HUB.env_gemini_key
    primary = f"{mask_key(main_key)}  ({'saved' if stored_main else 'server default'})" if main_key else "Not set"
    gem = HUB.gemini
    gem_status = "Configured" if (main_key or stored_backup) else "Not configured"
    if gem and gem.last_error and (not gem.last_ok_at or gem.last_error[1] > gem.last_ok_at): gem_status = f"Error ({gem.last_error[0]})"
    rows = [("Channel", (state["channel_title"] or state["channel_username"] or "-") if connected else "-"),
            ("Handle", (state["channel_username"] or "-") if connected else "-"),
            ("Status", status), ("Permissions", perms_text),
            ("Gemini API", gem_status), ("Primary key", primary), ("Backup key", mask_key(stored_backup) if stored_backup else "Not set")]
    activity = [(label, ago(HUB.last_post.get(key))) for key, label in FEATURE_LABELS.items()]
    text = ("<b>Channel Hub</b>\nAutomated publishing for your channel.\n\n" + table(rows, 13)
            + "\n<b>Publishing</b>  all features enabled\n" + esc(FEATURES) + "\n\n<b>Last activity</b>\n" + table(activity, 19))
    if HUB.last_error:
        text += "\n<b>Needs attention</b>\n" + "\n".join(f"{esc(FEATURE_LABELS.get(f, f))}: {esc(m)}" for f, (m, _t) in HUB.last_error.items())
    rows_kb = [[btn("Change channel" if connected else "Connect channel", "hub|chan"), btn("Gemini API", "hub|gem")],
               [btn("Settings", "hub|set"), btn("Verify and refresh", "hub|verify")]]
    return text, InlineKeyboardMarkup(rows_kb)


async def gemini_screen(store: Any) -> tuple[str, InlineKeyboardMarkup]:
    gem = HUB.gemini
    stored_main, stored_backup = await store.get("gemini_key"), await store.get("gemini_backup_key")
    if stored_main: primary = f"{mask_key(stored_main)}  (saved in bot)"
    elif HUB.env_gemini_key: primary = f"{mask_key(HUB.env_gemini_key)}  (server default)"
    else: primary = "Not set"
    configured = bool(stored_main or HUB.env_gemini_key or stored_backup)
    rows = [("Status", "Configured" if configured else "Not configured"), ("Primary key", primary),
            ("Backup key", f"{mask_key(stored_backup)}  (saved in bot)" if stored_backup else "Not set")]
    if gem and gem.last_ok_at: rows.append(("Last success", f"{ago(gem.last_ok_at)} ({'backup' if gem.last_ok_label == 'backup' else 'primary'} key)"))
    else: rows.append(("Last success", "No calls yet"))
    if gem and gem.last_error: rows.append(("Last error", f"{gem.last_error[0]} ({ago(gem.last_error[1])})"))
    text = ("<b>Gemini API</b>\nPowers news headlines and event analysis.\n\n" + table(rows, 14) +
            "\nThe primary key is used first; if it fails, the backup key takes over automatically and the admins are notified. "
            "Keys are validated before saving, and your message containing the key is deleted immediately."
            + ("\n\nThe server default key comes from the bot's GEMINI_API_KEY setting. Saving a key here overrides it." if not stored_main and HUB.env_gemini_key else ""))
    buttons = [[btn("Change primary key", "hub|gemset|main")], [btn("Set backup key" if not stored_backup else "Change backup key", "hub|gemset|backup")]]
    if stored_backup: buttons.append([btn("Remove backup key", "hub|gemdel")])
    buttons += [[btn("Test keys", "hub|gemtest")], BACK_HOME]
    return text, InlineKeyboardMarkup(buttons)


async def settings_screen(store: Any) -> tuple[str, InlineKeyboardMarkup]:
    g = store.get
    quiet_on = await g("quiet_enabled") == "1"
    rows = [("Morning digest", f"from {int(await g('digest_hour')):02d}:00 (Dhaka)"),
            ("Quiet hours", f"{await g('quiet_start')} to {await g('quiet_end')} (Dhaka), news only" if quiet_on else "Off"),
            ("Card number", "Live price" if await g("card_number") == "live" else "Crossed milestone"),
            ("Heatmap days", "Mondays only" if await g("us_market_days") == "monday" else "Monday to Friday"),
            ("Follow link", await g("follow_label"))]
    text = "<b>Settings</b>\n\n" + table(rows, 16)
    return text, kb([btn("Coins and alert steps", "hub|coins")], [btn("Digest time", "hub|ask|digest_hour"), btn("Quiet hours", "hub|quiet")],
                    [btn("Card number mode", "hub|cardnum"), btn("Heatmap days", "hub|usdays")], [btn("Links and tags", "hub|links")], BACK_HOME)


async def coins_screen(store: Any) -> tuple[str, InlineKeyboardMarkup]:
    rows_db = await store.fetch("SELECT symbol, step, flash_limit FROM hub_coins ORDER BY symbol")
    head = "<b>Coins and alert steps</b>\nA price card is posted each time a coin crosses a step level.\n\n"
    rows: list[list[InlineKeyboardButton]] = []
    data = []
    for r in rows_db:
        flash = f"{r['flash_limit']:g}%" if r["flash_limit"] is not None else "off"
        base = r["symbol"].split("/")[0]
        data.append((base, f"step ${r['step']:g}  |  flash {flash}"))
        rows.append([btn(f"{base} step", f"hub|ask|cstep|{r['symbol']}"), btn(f"{base} flash", f"hub|ask|cflash|{r['symbol']}"), btn("Remove", f"hub|cdel|{r['symbol']}")])
    text = head + (table(data, 8) if data else "No coins configured. Price alerts are off.")
    rows += [[btn("Add coin", "hub|ask|coin_add")], [btn("Back to Settings", "hub|set")]]
    return text, InlineKeyboardMarkup(rows)


PROMPTS = {
    "channel": "<b>Connect channel</b>\nSend the channel <b>@username</b>, for example <code>@mychannel</code>.\nFor a private channel, forward any post from it to this chat.",
    "gem_main": "<b>Primary Gemini key</b>\nSend the new API key. It is tested before saving, and your message is deleted right away.",
    "gem_backup": "<b>Backup Gemini key</b>\nSend the API key. It takes over automatically if the primary key fails.",
    "digest_hour": "<b>Digest time</b>\nSend the hour (0 to 11, Dhaka time) when the morning digest should go out, for example <code>9</code>.",
    "quiet": "<b>Quiet hours</b>\nSend the window in Dhaka time, for example <code>23:00-06:00</code>. Only news pauses during this window.",
    "coin_add": "<b>Add coin</b>\nSend the coin and step, for example <code>SOL 5</code> (alert every $5), or <code>SOL 5 -8</code> to also set a flash-crash limit of -8% in 24 h.",
    "cstep": "<b>Alert step</b>\nSend the new step in dollars, for example <code>500</code>.",
    "cflash": "<b>Flash-crash limit</b>\nSend the 24 h drop that triggers an alert, for example <code>-7</code>. Send <code>off</code> to disable.",
    "follow_url": "<b>Follow link</b>\nSend the URL the \"Follow\" line should open, for example <code>https://t.me/yourchannel</code>.",
    "follow_label": "<b>Follow text</b>\nSend the text shown after \"Follow:\" (currently CRYPTO UPDATE).",
    "alert_link": "<b>Price alert link</b>\nSend the URL the <code>@btc_price</code> tag in price alerts should open.",
}
CANCEL_KB = kb([btn("Cancel", "hub|cancel")])


async def send_or_edit(update: Update, text: str, markup: InlineKeyboardMarkup | None) -> None:
    q = update.callback_query
    if q is not None:
        try: await q.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML, disable_web_page_preview=True); return
        except BadRequest as exc:
            if "not modified" in str(exc).lower(): return
    await update.effective_chat.send_message(text, reply_markup=markup, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


def _uid(update: Update) -> int: return update.effective_user.id if update.effective_user else 0


async def set_pending(update: Update, store: Any, kind: str, arg: str = "") -> None:
    """Remember what the admin is about to type. Kept in the database so a bot restart does not lose it."""
    await store.put(f"pending_{_uid(update)}", json.dumps({"kind": kind, "arg": arg, "at": time.time()}))


async def get_pending(update: Update, store: Any) -> dict[str, Any] | None:
    raw = await store.get(f"pending_{_uid(update)}")
    if not raw: return None
    try: p = json.loads(raw)
    except ValueError: p = None
    if not p or time.time() - p["at"] > PENDING_TTL:
        await clear_pending(update, store); return None
    return p


async def clear_pending(update: Update, store: Any) -> None: await store.put(f"pending_{_uid(update)}", None)


# ---------------------------------------------------------------- command + buttons
async def need_db(update: Update) -> Any:
    store = await HUB.ensure_store()
    if store is None:
        await send_or_edit(update, "Channel Hub needs a PostgreSQL database. Set <code>DATABASE_URL</code> and restart the bot.", None)
    return store


async def cmd_channel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update): await update.effective_message.reply_text("This menu is available to admins only."); return
    store = await need_db(update)
    if store is not None:
        await clear_pending(update, store)
        text, markup = await home_screen(store, context.bot); await send_or_edit(update, text, markup)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update): await q.answer("Admins only", show_alert=True); raise ApplicationHandlerStop
    await q.answer()
    try: await route(update, context, (q.data or "").split("|")[1:])
    except ApplicationHandlerStop: raise
    except Exception as exc:  # noqa: BLE001 - a menu glitch must not crash the dispatcher
        log.exception("Hub menu error: %s", exc)
        await q.message.reply_text(f"Something went wrong: {exc}"[:300])
    raise ApplicationHandlerStop


async def route(update: Update, context: ContextTypes.DEFAULT_TYPE, a: list[str]) -> None:
    store = await need_db(update)
    if store is None: return
    act = a[0] if a else "home"
    bot = context.bot
    if act != "ask" and act not in {"gemset", "chan"}: await clear_pending(update, store)
    if act in {"home", "cancel"}:
        text, markup = await home_screen(store, bot); await send_or_edit(update, text, markup)
    elif act == "chan":
        await set_pending(update, store, "channel"); await send_or_edit(update, PROMPTS["channel"], CANCEL_KB)
    elif act == "verify":
        state = await channel_state(store)
        if not state["channel_id"]: text, markup = await home_screen(store, bot); await send_or_edit(update, text, markup); return
        active, message = await verify_and_activate(bot, store)
        if active:
            text, markup = await home_screen(store, bot); await send_or_edit(update, text, markup)
        else:
            await send_or_edit(update, message, kb([btn("Verify again", "hub|verify")], [btn("Use a different channel", "hub|chan")], BACK_HOME))
    elif act == "gem":
        text, markup = await gemini_screen(store); await send_or_edit(update, text, markup)
    elif act == "gemset":
        kind = "gem_backup" if a[1] == "backup" else "gem_main"
        await set_pending(update, store, kind); await send_or_edit(update, PROMPTS[kind], CANCEL_KB)
    elif act == "gemdel":
        await store.put("gemini_backup_key", None); HUB.gemini.forget(); text, markup = await gemini_screen(store); await send_or_edit(update, text, markup)
    elif act == "gemtest":
        await send_or_edit(update, "Testing keys...", None)
        lines = []
        for label, key in await HUB.gemini.keys():
            ok, kind = await HUB.gemini.check_key(key)
            result = "Working" if ok and kind == "ok" else "Valid, quota exhausted" if ok else f"Failed ({kind})"
            lines.append((f"{'Primary' if label == 'main' else 'Backup'} {mask_key(key)}", result))
        body = table(lines, 22) if lines else "No keys configured."
        await send_or_edit(update, "<b>Key test</b>\n\n" + body, kb([btn("Back to Gemini API", "hub|gem")], BACK_HOME))
    elif act == "set":
        text, markup = await settings_screen(store); await send_or_edit(update, text, markup)
    elif act == "coins":
        text, markup = await coins_screen(store); await send_or_edit(update, text, markup)
    elif act == "cdel":
        await store.execute("DELETE FROM hub_coins WHERE symbol=$1", a[1]); text, markup = await coins_screen(store); await send_or_edit(update, text, markup)
    elif act == "ask":
        kind, arg = a[1], (a[2] if len(a) > 2 else "")
        await set_pending(update, store, kind, arg); await send_or_edit(update, PROMPTS[kind], CANCEL_KB)
    elif act == "quiet":
        on = await store.get("quiet_enabled") == "1"
        state = f"On, {await store.get('quiet_start')} to {await store.get('quiet_end')} (Dhaka time)" if on else "Off"
        text = ("<b>Quiet hours</b>\n\n" + table([("Status", state)], 8) +
                "\nNews posts pause during this window. Price alerts, events, digest and heatmap keep running.")
        await send_or_edit(update, text, kb([btn("Turn off" if on else "Turn on", "hub|quiettoggle")], [btn("Change window", "hub|ask|quiet")], [btn("Back to Settings", "hub|set")]))
    elif act == "quiettoggle":
        await store.put("quiet_enabled", "0" if await store.get("quiet_enabled") == "1" else "1"); await route(update, context, ["quiet"])
    elif act == "cardnum":
        await store.put("card_number", "milestone" if await store.get("card_number") == "live" else "live"); text, markup = await settings_screen(store); await send_or_edit(update, text, markup)
    elif act == "usdays":
        await store.put("us_market_days", "weekdays" if await store.get("us_market_days") == "monday" else "monday"); text, markup = await settings_screen(store); await send_or_edit(update, text, markup)
    elif act == "links":
        text = ("<b>Links and tags</b>\n\n" + table([("Follow link", await store.get("follow_url")), ("Follow text", await store.get("follow_label")),
                                                    ("Alert link", await store.get("alert_link_url"))], 13))
        await send_or_edit(update, text, kb([btn("Follow link", "hub|ask|follow_url"), btn("Follow text", "hub|ask|follow_label")], [btn("Alert link", "hub|ask|alert_link")], [btn("Back to Settings", "hub|set")]))


# ---------------------------------------------------------------- typed answers
async def on_pending_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update) or update.effective_chat.type != "private": return
    store = await HUB.ensure_store()
    if store is None: return
    pending = await get_pending(update, store)
    if not pending: return
    msg = update.effective_message
    kind, arg = pending["kind"], pending["arg"]
    text = (msg.text or "").strip()
    try:
        if kind == "channel": done = await answer_channel(update, context, store)
        elif kind in {"gem_main", "gem_backup"}: done = await answer_gemini(update, context, store, kind, text)
        else: done = await answer_setting(update, context, store, kind, arg, text)
    except ApplicationHandlerStop: raise
    except Exception as exc:  # noqa: BLE001
        log.exception("Hub input error: %s", exc); await msg.reply_text(f"Something went wrong: {exc}"[:300]); done = False
    if done: await clear_pending(update, store)
    raise ApplicationHandlerStop


async def answer_channel(update: Update, context: ContextTypes.DEFAULT_TYPE, store: Any) -> bool:
    msg = update.effective_message
    origin = getattr(msg, "forward_origin", None)
    target: Any = getattr(getattr(origin, "chat", None), "id", None) if origin is not None else parse_channel_ref(msg.text or "")
    if target is None:
        await msg.reply_text("That does not look like a channel. Send an <code>@username</code>, or forward a post from a private channel.", parse_mode=ParseMode.HTML, reply_markup=CANCEL_KB); return False
    try: chat = await context.bot.get_chat(target)
    except TelegramError as exc:
        await msg.reply_text(f"Channel not found ({esc(str(exc)[:80])}). Check the username, or forward a post if the channel is private.", parse_mode=ParseMode.HTML, reply_markup=CANCEL_KB); return False
    if chat.type != "channel":
        await msg.reply_text("That is not a channel (it is a group or a user). Send a channel username.", reply_markup=CANCEL_KB); return False
    await set_channel(store, chat)
    active, message = await verify_and_activate(context.bot, store)
    await msg.reply_text(message, parse_mode=ParseMode.HTML,
                         reply_markup=kb(BACK_HOME) if active else kb([btn("Verify", "hub|verify")], BACK_HOME))
    return True


async def answer_gemini(update: Update, context: ContextTypes.DEFAULT_TYPE, store: Any, kind: str, text: str) -> bool:
    msg = update.effective_message
    try: await msg.delete()                                  # the key never stays in the chat history
    except TelegramError: pass
    chat_id = update.effective_chat.id
    if not looks_like_key(text):
        await context.bot.send_message(chat_id, "That does not look like a Gemini API key. Send the key again.", reply_markup=CANCEL_KB); return False
    note = await context.bot.send_message(chat_id, "Testing key...")
    ok, why = await HUB.gemini.check_key(text)
    if not ok:
        reason = {"auth": "the key is invalid or lacks permission", "model": "the model was not found", "timeout": "Gemini did not respond",
                  "overloaded": "Gemini is overloaded"}.get(why, "the test call failed")
        await note.edit_text(f"Key not saved: {reason}. Send the key again.", reply_markup=CANCEL_KB); return False
    await store.put("gemini_key" if kind == "gem_main" else "gemini_backup_key", text.strip())
    HUB.gemini.forget()
    extra = "\nNote: the key is valid but its quota is currently exhausted." if why == "quota" else ""
    which = "Primary" if kind == "gem_main" else "Backup"
    await note.edit_text(f"{which} key saved ({mask_key(text)}).{extra}\nYour message containing the key was deleted.",
                         reply_markup=kb([btn("Back to Gemini API", "hub|gem")], BACK_HOME))
    return True


async def answer_setting(update: Update, context: ContextTypes.DEFAULT_TYPE, store: Any, kind: str, arg: str, text: str) -> bool:
    msg = update.effective_message
    async def done(message: str, back: str, label: str = "Back") -> bool:
        await msg.reply_text("Saved. " + message, reply_markup=kb([btn(label, back)], BACK_HOME)); return True
    async def bad(message: str) -> bool:
        await msg.reply_text(message, reply_markup=CANCEL_KB); return False
    if kind == "digest_hour":
        try: hour = int(ascii_digits(text))
        except ValueError: return await bad("Send a number from 0 to 11.")
        if not 0 <= hour <= 11: return await bad("Send a number from 0 to 11.")
        await store.put("digest_hour", str(hour)); return await done(f"The morning digest now goes out from {hour:02d}:00 (Dhaka time).", "hub|set", "Back to Settings")
    if kind == "quiet":
        window = parse_window(text)
        if not window: return await bad("Use this format: 23:00-06:00")
        await store.put("quiet_start", window[0]); await store.put("quiet_end", window[1]); await store.put("quiet_enabled", "1")
        return await done(f"Quiet hours are on: {window[0]} to {window[1]} (Dhaka time).", "hub|quiet", "Back to Quiet hours")
    if kind in {"follow_url", "alert_link"}:
        url = parse_url(text)
        if not url: return await bad("Send a link starting with http:// or https://")
        await store.put(kind, url); return await done("The link was updated.", "hub|links", "Back to Links and tags")
    if kind == "follow_label":
        label = " ".join(text.split())
        if not 1 <= len(label) <= 40: return await bad("Send between 1 and 40 characters.")
        await store.put("follow_label", label); return await done("The text was updated.", "hub|links", "Back to Links and tags")
    if kind == "coin_add":
        parsed = parse_coin_line(text)
        if not parsed: return await bad("Use this format: SOL 5  or  SOL 5 -8")
        base, step, flash = parsed; symbol = f"{base}/USDT"
        if await hub_market.fetch_snapshot(symbol) is None: return await bad(f"No price found for {symbol}. Check the coin symbol.")
        await store.execute("INSERT INTO hub_coins(symbol,step,flash_limit) VALUES($1,$2,$3) ON CONFLICT(symbol) DO UPDATE SET step=EXCLUDED.step, flash_limit=EXCLUDED.flash_limit, last_milestone=NULL, last_price=NULL", symbol, step, flash)
        return await done(f"{symbol} added: step ${step:g}, flash-crash limit {flash:g}%. The current price is the baseline, so no alert is sent right now.", "hub|coins", "Back to Coins")
    if kind == "cstep":
        try: step = float(ascii_digits(text))
        except ValueError: return await bad("Send a number, for example 500.")
        if step <= 0: return await bad("The step must be greater than zero.")
        await store.execute("UPDATE hub_coins SET step=$2, last_milestone=NULL, last_price=NULL WHERE symbol=$1", arg, step)
        return await done(f"{arg} step is now ${step:g}. The baseline restarts from the current price.", "hub|coins", "Back to Coins")
    if kind == "cflash":
        value = parse_flash(text)
        if value is False: return await bad("Send a value such as -7, or off to disable.")
        await store.execute("UPDATE hub_coins SET flash_limit=$2 WHERE symbol=$1", arg, value)
        return await done(f"{arg} flash-crash limit: {'off' if value is None else f'{value:g}%'}.", "hub|coins", "Back to Coins")
    return True


# ---------------------------------------------------------------- channel watch
async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The bot's own status in some chat changed: confirm a pending connection, or notice losing the live one."""
    change = update.my_chat_member
    if change is None or change.chat.type != "channel": return
    store = await HUB.ensure_store()
    if store is None: return
    state = await channel_state(store)
    if str(change.chat.id) != (state["channel_id"] or ""): return
    status = state["channel_status"]
    if status in {"waiting", "lost"}:
        if change.new_chat_member.status == "administrator":
            active, message = await verify_and_activate(context.bot, store)
            if active: await HUB.notify_admins(message)
    elif status == "active":
        perms = await check_permissions(context.bot, change.chat.id)
        if not perms.ok: await HUB.mark_lost("the bot is no longer an admin or lost Post Messages")
        elif perms.warnings(): await HUB.notify_admins("<b>Channel permissions changed</b>\n" + "\n".join(esc(w) for w in perms.warnings()), key="perm-warn", every=3600)


async def watch_channel() -> None:
    """Every 10 minutes: notice a lost channel, and quietly recover when the bot is an admin again."""
    store = await HUB.ensure_store()
    if store is None or HUB.bot is None: return
    state = await channel_state(store)
    if not state["channel_id"] or state["channel_status"] not in {"active", "lost"}: return
    perms = await check_permissions(HUB.bot, int(state["channel_id"]))
    if state["channel_status"] == "active":
        if perms.error and "chat not found" not in perms.error.lower() and "forbidden" not in perms.error.lower(): return   # network hiccup: judge next time
        if not perms.ok: await HUB.mark_lost(perms.error or "the bot is no longer an admin or lost Post Messages")
        elif perms.warnings(): await HUB.notify_admins("<b>Limited channel permissions</b>\n" + "\n".join(esc(w) for w in perms.warnings()), key="perm-warn", every=24 * 3600)
    elif perms.ok:
        await activate(store)
        await HUB.notify_admins("<b>Reconnected</b>\nThe bot is an admin again and publishing has resumed.\n\n" + success_text(state, perms))


# ---------------------------------------------------------------- wiring (called from bot.py)
async def job_news(context: ContextTypes.DEFAULT_TYPE) -> None: await hub_news.run_news_cycle()
async def job_price(context: ContextTypes.DEFAULT_TYPE) -> None: await hub_market.price_pass()
async def job_events(context: ContextTypes.DEFAULT_TYPE) -> None: await hub_market.check_economic_events()
async def job_housekeeping(context: ContextTypes.DEFAULT_TYPE) -> None: await hub_market.housekeeping_pass()
async def job_watch(context: ContextTypes.DEFAULT_TYPE) -> None: await watch_channel()
async def job_daily(context: ContextTypes.DEFAULT_TYPE) -> None:
    store = await HUB.ensure_store()
    if store is not None:
        await store.execute("DELETE FROM hub_posted_items WHERE created_at < NOW() - INTERVAL '60 days'")
        await store.cleanup_claims()


def handlers() -> list[tuple[Any, int]]:
    """(handler, group). Group -1 runs before bot.py's own handlers; ApplicationHandlerStop keeps hub input away from them."""
    return [(CommandHandler("channel", cmd_channel), 0),
            (CallbackQueryHandler(on_callback, pattern=r"^hub\|"), -1),
            (MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.FORWARDED, on_pending_message), -1),
            (ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER), -1)]


def register_jobs(job_queue: Any, guard: Callable[[Any], Any]) -> None:
    job_queue.run_repeating(guard(job_news), interval=90, first=80, name="hub-news")
    job_queue.run_repeating(guard(job_price), interval=40, first=55, name="hub-price")
    job_queue.run_repeating(guard(job_events), interval=60, first=65, name="hub-events")
    job_queue.run_repeating(guard(job_housekeeping), interval=60, first=70, name="hub-housekeeping")
    job_queue.run_repeating(guard(job_watch), interval=600, first=120, name="hub-channel-watch")
    job_queue.run_repeating(guard(job_daily), interval=86400, first=900, name="hub-daily-cleanup")


async def startup(application: Any) -> None:
    """Called from bot.py's post_init after the database pool exists."""
    HUB.bot = application.bot
    try: await HUB.ensure_store()
    except Exception as exc:  # noqa: BLE001 - the main bot must still start if the hub schema fails
        log.exception("Hub schema setup failed: %s", exc)
