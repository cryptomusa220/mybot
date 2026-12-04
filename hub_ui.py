"""Channel Hub admin menu (/channel): connect the channel, manage the Gemini keys, tweak settings, watch the channel.

Flow for a new channel: /channel -> "চ্যানেল সেট" -> send @username (or forward any post of a private channel) ->
the bot asks to be added as a channel admin -> it notices by itself (or on the "যাচাই করুন" button) and confirms.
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
from hub_core import HUB, bn_num, esc, mask_key, parse_hhmm

log = logging.getLogger("crypto_analyst.hub.ui")
PENDING_TTL = 600
FEATURES = "নিউজ, প্রাইস অ্যালার্ট, ফ্ল্যাশ ক্র্যাশ, ইকোনমিক ইভেন্ট, সকালের ডাইজেস্ট, US মার্কেট হিটম্যাপ"
FEATURE_LABELS = {"news": "নিউজ", "price": "প্রাইস", "flash": "ফ্ল্যাশ", "event": "ইভেন্ট", "digest": "ডাইজেস্ট", "market": "হিটম্যাপ"}
_ASCII = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


def btn(text: str, data: str) -> InlineKeyboardButton: return InlineKeyboardButton(text, callback_data=data)
def kb(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup: return InlineKeyboardMarkup(list(rows))
BACK_HOME = [btn("← Channel Hub", "hub|home")]


def ascii_digits(text: str) -> str: return (text or "").translate(_ASCII)


def ago(ts: float | None) -> str:
    if not ts: return "—"
    s = max(0, int(time.time() - ts))
    if s < 60: return "এইমাত্র"
    if s < 3600: return f"{bn_num(s // 60)} মিনিট আগে"
    if s < 86400: return f"{bn_num(s // 3600)} ঘণ্টা আগে"
    return f"{bn_num(s // 86400)} দিন আগে"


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
    return bool(re.fullmatch(r"[A-Za-z0-9_\-]{20,120}", (text or "").strip()))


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
        if self.ok and not self.can_edit: out.append("⚠️ Edit Messages নেই: ইভেন্টের মেসেজ এডিট ও পিন হবে না")
        if self.ok and not self.can_delete: out.append("⚠️ Delete Messages নেই: পুরনো NEUTRAL নিউজ মুছবে না")
        return out

    def line(self) -> str:
        if self.error: return f"❌ যাচাই করা যায়নি ({esc(self.error[:80])})"
        if not self.is_admin: return "❌ বট এখনো অ্যাডমিন নয়"
        mark = lambda v: "✅" if v else "❌"  # noqa: E731
        return f"{mark(self.can_post)} পোস্ট  {mark(self.can_edit)} এডিট/পিন  {mark(self.can_delete)} ডিলিট"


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
    lines = [f"✅ হয়ে গেছে! {channel_label(state)} চ্যানেল সংযুক্ত হয়েছে।", "",
             f"এখন থেকে পোস্ট আসা শুরু হবে: {FEATURES}।", "", "পারমিশন: " + perms.line()]
    return "\n".join(lines + perms.warnings())


async def verify_and_activate(bot: Any, store: Any) -> tuple[bool, str]:
    """Check the saved channel; activate on success. Returns (active, message to show)."""
    state = await channel_state(store)
    if not state["channel_id"]: return False, "আগে চ্যানেল সেট করুন।"
    perms = await check_permissions(bot, int(state["channel_id"]))
    if perms.ok:
        await activate(store)
        return True, success_text(state, perms)
    return False, (f"⏳ {channel_label(state)}\nপারমিশন: {perms.line()}\n\n" + await add_admin_instructions(bot, perms))


async def add_admin_instructions(bot: Any, perms: Perms | None = None) -> str:
    me = await bot.get_me()
    need = "" if perms is None or not perms.is_admin else "বট অ্যাডমিন আছে, কিন্তু <b>Post Messages</b> পারমিশন নেই। সেটা চালু করুন।\n\n"
    return (need + "বটকে চ্যানেলের অ্যাডমিন বানান:\n"
            "১. চ্যানেল খুলুন → চ্যানেলের নামে চাপুন → Administrators → Add Administrator\n"
            f"২. <code>@{esc(me.username)}</code> খুঁজে যোগ করুন\n"
            "৩. পারমিশনে চালু রাখুন: <b>Post Messages</b> (আবশ্যক), <b>Edit Messages</b> (ইভেন্ট এডিট ও পিন), <b>Delete Messages</b> (পুরনো নিউজ মুছতে)\n"
            "৪. সেভ করলে বট নিজেই জানিয়ে দেবে। না জানালে নিচের বাটনে চাপুন।")


# ---------------------------------------------------------------- screens
async def home_screen(store: Any) -> tuple[str, InlineKeyboardMarkup]:
    state = await channel_state(store)
    status = state["channel_status"] or ""
    if not state["channel_id"]: chan = "⚪ সেট করা হয়নি"
    else:
        icon = {"active": "🟢 চালু", "waiting": "🟡 বটকে অ্যাডমিন বানানোর অপেক্ষায়", "lost": "🔴 সংযোগ নেই (পোস্ট বন্ধ)"}.get(status, "⚪")
        chan = f"{channel_label(state)} {icon}"
    gem = HUB.gemini
    keys = await gem.keys() if gem else []
    key_line = ", ".join(f"{label} {mask_key(k)}" for label, k in keys) or "❌ কোনো key নেই"
    last = " • ".join(f"{FEATURE_LABELS[f]} {ago(HUB.last_post.get(f))}" for f in FEATURE_LABELS)
    text = (f"📡 <b>Channel Hub</b>\n\nচ্যানেল: {chan}\n🔑 Gemini: {esc(key_line)}\n"
            f"✅ ৬টি ফিচার সবসময় চালু: {FEATURES}\n\n🕒 শেষ পোস্ট: {last}")
    if HUB.last_error:
        text += "\n⚠️ সমস্যা: " + "; ".join(f"{FEATURE_LABELS.get(f, f)}: {esc(m)}" for f, (m, _t) in HUB.last_error.items())
    rows = [[btn("📡 চ্যানেল সেট/বদল", "hub|chan"), btn("🔑 Gemini key", "hub|gem")], [btn("⚙️ সেটিংস", "hub|set")]]
    rows[-1].append(btn("🔄 যাচাই/রিফ্রেশ", "hub|verify"))
    return text, InlineKeyboardMarkup(rows)


async def gemini_screen(store: Any) -> tuple[str, InlineKeyboardMarkup]:
    gem = HUB.gemini
    stored_main, stored_backup = await store.get("gemini_key"), await store.get("gemini_backup_key")
    main = mask_key(stored_main) if stored_main else ("mybot-এর GEMINI_API_KEY (ডিফল্ট)" if HUB.env_gemini_key else "❌ সেট নেই")
    lines = ["🔑 <b>Gemini API key</b>", "", f"প্রধান: <code>{esc(main)}</code>", f"ব্যাকআপ: <code>{esc(mask_key(stored_backup)) if stored_backup else 'নেই'}</code>", ""]
    if gem and gem.last_ok_at: lines.append(f"শেষ সফল কল: {ago(gem.last_ok_at)} ({'ব্যাকআপ' if gem.last_ok_label == 'backup' else 'প্রধান'} key)")
    if gem and gem.last_error: lines.append(f"শেষ সমস্যা: {esc(gem.last_error[0])} ({ago(gem.last_error[1])})")
    lines += ["", "key কাজ না করলে এখান থেকে নতুন key দিন। প্রধান key ফেল করলে ব্যাকআপ নিজে থেকেই চলবে। আপনার পাঠানো key-এর মেসেজ আমি সাথে সাথে মুছে দেব।"]
    rows = [[btn("✏️ প্রধান key বদলান", "hub|gemset|main")], [btn("➕ ব্যাকআপ key দিন/বদলান", "hub|gemset|backup")]]
    if stored_backup: rows.append([btn("🗑 ব্যাকআপ মুছুন", "hub|gemdel")])
    rows += [[btn("🧪 key টেস্ট", "hub|gemtest")], BACK_HOME]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def settings_screen(store: Any) -> tuple[str, InlineKeyboardMarkup]:
    g = store.get
    quiet_on = await g("quiet_enabled") == "1"
    text = ("⚙️ <b>সেটিংস</b>\n\n"
            f"🕘 সকালের ডাইজেস্ট: {bn_num(await g('digest_hour'))}:০০ (ঢাকা) থেকে ১১:৫৯\n"
            f"🌙 কোয়াইট আওয়ার (শুধু নিউজ বন্ধ): {'চালু ' + bn_num(await g('quiet_start')) + ' - ' + bn_num(await g('quiet_end')) if quiet_on else 'বন্ধ'}\n"
            f"🖼 কার্ডের বড় সংখ্যা: {'লাইভ দাম' if await g('card_number') == 'live' else 'ক্রস করা মাইলস্টোন'}\n"
            f"🇺🇸 US মার্কেট হিটম্যাপ: {'শুধু সোমবার' if await g('us_market_days') == 'monday' else 'সোম থেকে শুক্র'}\n"
            f"🔗 Follow লিংক: {esc(await g('follow_label'))}")
    return text, kb([btn("🪙 কয়েন ও অ্যালার্ট ধাপ", "hub|coins")], [btn("🕘 ডাইজেস্টের সময়", "hub|ask|digest_hour"), btn("🌙 কোয়াইট আওয়ার", "hub|quiet")],
                    [btn("🖼 কার্ডের সংখ্যা বদলান", "hub|cardnum"), btn("🇺🇸 হিটম্যাপের দিন", "hub|usdays")], [btn("🔗 লিংক ও ট্যাগ", "hub|links")], BACK_HOME)


async def coins_screen(store: Any) -> tuple[str, InlineKeyboardMarkup]:
    rows_db = await store.fetch("SELECT symbol, step, flash_limit FROM hub_coins ORDER BY symbol")
    lines = ["🪙 <b>কয়েন ও অ্যালার্ট ধাপ</b>", "প্রতিটি ধাপ পার হলেই প্রাইস কার্ড যায়।", ""]
    rows: list[list[InlineKeyboardButton]] = []
    for r in rows_db:
        flash = f"{r['flash_limit']:g}%" if r["flash_limit"] is not None else "বন্ধ"
        lines.append(f"• {esc(r['symbol'])}: ধাপ ${r['step']:g}, ফ্ল্যাশ ক্র্যাশ {flash}")
        base = r["symbol"].split("/")[0]
        rows.append([btn(f"{base} ধাপ", f"hub|ask|cstep|{r['symbol']}"), btn(f"{base} ফ্ল্যাশ", f"hub|ask|cflash|{r['symbol']}"), btn("🗑", f"hub|cdel|{r['symbol']}")])
    if not rows_db: lines.append("কোনো কয়েন নেই, প্রাইস অ্যালার্ট বন্ধ।")
    rows += [[btn("➕ কয়েন যোগ", "hub|ask|coin_add")], [btn("← সেটিংস", "hub|set")]]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


PROMPTS = {
    "channel": "চ্যানেলের <b>@ইউজারনেম</b> পাঠান (যেমন <code>@mychannel</code>)।\nপ্রাইভেট চ্যানেল হলে চ্যানেলের যেকোনো একটা পোস্ট এখানে ফরওয়ার্ড করুন।",
    "gem_main": "নতুন <b>প্রধান Gemini API key</b> পাঠান। আমি টেস্ট করে সেভ করব এবং আপনার মেসেজ মুছে দেব।",
    "gem_backup": "<b>ব্যাকআপ Gemini API key</b> পাঠান। প্রধান key ফেল করলে এটা নিজে থেকেই চলবে।",
    "digest_hour": "সকালের ডাইজেস্ট কোন ঘণ্টা থেকে যাবে? ০ থেকে ১১ এর মধ্যে একটা সংখ্যা পাঠান (ঢাকা সময়, যেমন <code>9</code>)।",
    "quiet": "কোয়াইট আওয়ার পাঠান ঢাকা সময়ে, যেমন <code>23:00-06:00</code>। এই সময়ে শুধু নিউজ বন্ধ থাকবে।",
    "coin_add": "কয়েন ও ধাপ পাঠান। যেমন <code>SOL 5</code> (প্রতি $5 ধাপে অ্যালার্ট) বা <code>SOL 5 -8</code> (সাথে ২৪ ঘণ্টায় -8% পড়লে ফ্ল্যাশ ক্র্যাশ)।",
    "cstep": "নতুন ধাপ (ডলারে) পাঠান, যেমন <code>500</code>।",
    "cflash": "ফ্ল্যাশ ক্র্যাশের সীমা পাঠান, যেমন <code>-7</code> (২৪ ঘণ্টায় ৭% পড়লে)। বন্ধ করতে <code>off</code>।",
    "follow_url": "\"Follow\" লেখায় যে লিংকে যাবে সেটা পাঠান (যেমন <code>https://t.me/yourchannel</code>)।",
    "follow_label": "\"Follow:\" এর পরে যে লেখা থাকবে সেটা পাঠান (এখন: CRYPTO UPDATE)।",
    "alert_link": "প্রাইস অ্যালার্টের <code>@btc_price</code> লেখায় যে লিংকে যাবে সেটা পাঠান।",
}
CANCEL_KB = kb([btn("❌ বাতিল", "hub|cancel")])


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
        await send_or_edit(update, "Channel Hub চালাতে <code>DATABASE_URL</code> লাগবে (PostgreSQL)।", None)
    return store


async def cmd_channel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update): await update.effective_message.reply_text("এই মেনু শুধু Admin ব্যবহার করতে পারবেন।"); return
    store = await need_db(update)
    if store is not None:
        await clear_pending(update, store)
        text, markup = await home_screen(store); await send_or_edit(update, text, markup)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update): await q.answer("Admin only", show_alert=True); raise ApplicationHandlerStop
    await q.answer()
    try: await route(update, context, (q.data or "").split("|")[1:])
    except ApplicationHandlerStop: raise
    except Exception as exc:  # noqa: BLE001 - a menu glitch must not crash the dispatcher
        log.exception("Hub menu error: %s", exc)
        await q.message.reply_text(f"⚠️ সমস্যা হয়েছে: {exc}"[:300])
    raise ApplicationHandlerStop


async def route(update: Update, context: ContextTypes.DEFAULT_TYPE, a: list[str]) -> None:
    store = await need_db(update)
    if store is None: return
    act = a[0] if a else "home"
    bot = context.bot
    if act != "ask" and act not in {"gemset", "chan"}: await clear_pending(update, store)
    if act == "home":
        text, markup = await home_screen(store); await send_or_edit(update, text, markup)
    elif act == "cancel":
        await clear_pending(update, store); text, markup = await home_screen(store); await send_or_edit(update, text, markup)
    elif act == "chan":
        await set_pending(update, store, "channel"); await send_or_edit(update, PROMPTS["channel"], CANCEL_KB)
    elif act == "verify":
        state = await channel_state(store)
        if not state["channel_id"]: text, markup = await home_screen(store); await send_or_edit(update, text, markup); return
        active, message = await verify_and_activate(bot, store)
        await send_or_edit(update, message, kb(BACK_HOME) if active else kb([btn("🔄 যাচাই করুন", "hub|verify")], [btn("📡 অন্য চ্যানেল", "hub|chan")], BACK_HOME))
    elif act == "gem":
        text, markup = await gemini_screen(store); await send_or_edit(update, text, markup)
    elif act == "gemset":
        kind = "gem_backup" if a[1] == "backup" else "gem_main"
        await set_pending(update, store, kind); await send_or_edit(update, PROMPTS[kind], CANCEL_KB)
    elif act == "gemdel":
        await store.put("gemini_backup_key", None); HUB.gemini.forget(); text, markup = await gemini_screen(store); await send_or_edit(update, text, markup)
    elif act == "gemtest":
        await send_or_edit(update, "🧪 key টেস্ট করছি…", None)
        lines = []
        for label, key in await HUB.gemini.keys():
            ok, kind = await HUB.gemini.check_key(key)
            lines.append(f"{'প্রধান' if label == 'main' else 'ব্যাকআপ'} {mask_key(key)}: " + ("✅ কাজ করছে" if ok and kind == "ok" else "⚠️ ঠিক আছে কিন্তু কোটা শেষ" if ok else f"❌ {kind}"))
        await send_or_edit(update, "🧪 <b>key টেস্ট</b>\n\n" + (esc("\n".join(lines)) or "কোনো key নেই।"), kb([btn("🔑 Gemini key", "hub|gem")], BACK_HOME))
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
        text = f"🌙 <b>কোয়াইট আওয়ার</b>\nএখন: {'চালু ' + esc(await store.get('quiet_start')) + ' - ' + esc(await store.get('quiet_end')) + ' (ঢাকা)' if on else 'বন্ধ'}\nএই সময়ে শুধু নিউজ পোস্ট বন্ধ থাকবে। প্রাইস, ইভেন্ট, ডাইজেস্ট ও হিটম্যাপ চলবে।"
        await send_or_edit(update, text, kb([btn("🔴 বন্ধ করুন" if on else "🟢 চালু করুন", "hub|quiettoggle")], [btn("🕒 সময় বদলান", "hub|ask|quiet")], [btn("← সেটিংস", "hub|set")]))
    elif act == "quiettoggle":
        await store.put("quiet_enabled", "0" if await store.get("quiet_enabled") == "1" else "1"); await route(update, context, ["quiet"])
    elif act == "cardnum":
        await store.put("card_number", "milestone" if await store.get("card_number") == "live" else "live"); text, markup = await settings_screen(store); await send_or_edit(update, text, markup)
    elif act == "usdays":
        await store.put("us_market_days", "weekdays" if await store.get("us_market_days") == "monday" else "monday"); text, markup = await settings_screen(store); await send_or_edit(update, text, markup)
    elif act == "links":
        text = (f"🔗 <b>লিংক ও ট্যাগ</b>\n\nFollow লিংক: {esc(await store.get('follow_url'))}\nFollow লেখা: {esc(await store.get('follow_label'))}\nপ্রাইস অ্যালার্ট লিংক: {esc(await store.get('alert_link_url'))}")
        await send_or_edit(update, text, kb([btn("Follow লিংক", "hub|ask|follow_url"), btn("Follow লেখা", "hub|ask|follow_label")], [btn("অ্যালার্ট লিংক", "hub|ask|alert_link")], [btn("← সেটিংস", "hub|set")]))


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
        log.exception("Hub input error: %s", exc); await msg.reply_text(f"⚠️ সমস্যা হয়েছে: {exc}"[:300]); done = False
    if done: await clear_pending(update, store)
    raise ApplicationHandlerStop


async def answer_channel(update: Update, context: ContextTypes.DEFAULT_TYPE, store: Any) -> bool:
    msg = update.effective_message
    origin = getattr(msg, "forward_origin", None)
    target: Any = getattr(getattr(origin, "chat", None), "id", None) if origin is not None else parse_channel_ref(msg.text or "")
    if target is None:
        await msg.reply_text("ইউজারনেম বুঝতে পারিনি। <code>@mychannel</code> লিখুন, অথবা প্রাইভেট চ্যানেলের একটা পোস্ট ফরওয়ার্ড করুন।", parse_mode=ParseMode.HTML, reply_markup=CANCEL_KB); return False
    try: chat = await context.bot.get_chat(target)
    except TelegramError as exc:
        await msg.reply_text(f"চ্যানেলটা খুঁজে পাইনি ({esc(str(exc)[:80])})। ইউজারনেম ঠিক আছে কিনা দেখুন। প্রাইভেট চ্যানেল হলে একটা পোস্ট ফরওয়ার্ড করুন।", parse_mode=ParseMode.HTML, reply_markup=CANCEL_KB); return False
    if chat.type != "channel":
        await msg.reply_text("এটা চ্যানেল নয় (গ্রুপ বা ইউজার)। চ্যানেলের ইউজারনেম দিন।", reply_markup=CANCEL_KB); return False
    await set_channel(store, chat)
    active, message = await verify_and_activate(context.bot, store)
    await msg.reply_text(("📡 চ্যানেল পেয়েছি। " if not active else "") + message, parse_mode=ParseMode.HTML,
                         reply_markup=kb(BACK_HOME) if active else kb([btn("🔄 যাচাই করুন", "hub|verify")], BACK_HOME))
    return True


async def answer_gemini(update: Update, context: ContextTypes.DEFAULT_TYPE, store: Any, kind: str, text: str) -> bool:
    msg = update.effective_message
    try: await msg.delete()                                  # the key never stays in the chat history
    except TelegramError: pass
    if not looks_like_key(text):
        await context.bot.send_message(update.effective_chat.id, "এটা Gemini key-এর মতো মনে হচ্ছে না। ঠিক key আবার পাঠান।", reply_markup=CANCEL_KB); return False
    note = await context.bot.send_message(update.effective_chat.id, "🧪 key টেস্ট করছি…")
    ok, why = await HUB.gemini.check_key(text)
    if not ok:
        reason = {"auth": "key ঠিক নেই বা permission নেই", "model": "মডেল পাওয়া যায়নি", "timeout": "Gemini সাড়া দেয়নি", "overloaded": "Gemini এখন ব্যস্ত"}.get(why, "টেস্ট কল ব্যর্থ")
        await note.edit_text(f"❌ key সেভ হয়নি: {reason}। আবার পাঠান।", reply_markup=CANCEL_KB); return False
    await store.put("gemini_key" if kind == "gem_main" else "gemini_backup_key", text.strip())
    HUB.gemini.forget()
    extra = "\n⚠️ key ঠিক আছে কিন্তু এখন কোটা শেষ।" if why == "quota" else ""
    which = "প্রধান" if kind == "gem_main" else "ব্যাকআপ"
    await note.edit_text(f"✅ {which} key সেভ হয়েছে ({mask_key(text)})।{extra}\n🔒 আপনার মেসেজটা মুছে দিয়েছি।", reply_markup=kb([btn("🔑 Gemini key", "hub|gem")], BACK_HOME))
    return True


async def answer_setting(update: Update, context: ContextTypes.DEFAULT_TYPE, store: Any, kind: str, arg: str, text: str) -> bool:
    msg = update.effective_message
    async def done(message: str, back: str) -> bool:
        await msg.reply_text("✅ " + message, reply_markup=kb([btn("← ফিরে যান", back)], BACK_HOME)); return True
    async def bad(message: str) -> bool:
        await msg.reply_text("⚠️ " + message, reply_markup=CANCEL_KB); return False
    if kind == "digest_hour":
        try: hour = int(ascii_digits(text))
        except ValueError: return await bad("০ থেকে ১১ এর মধ্যে একটা সংখ্যা দিন।")
        if not 0 <= hour <= 11: return await bad("০ থেকে ১১ এর মধ্যে একটা সংখ্যা দিন।")
        await store.put("digest_hour", str(hour)); return await done(f"ডাইজেস্ট এখন {bn_num(hour)}:০০ থেকে যাবে।", "hub|set")
    if kind == "quiet":
        window = parse_window(text)
        if not window: return await bad("এই ফরম্যাটে দিন: 23:00-06:00")
        await store.put("quiet_start", window[0]); await store.put("quiet_end", window[1]); await store.put("quiet_enabled", "1")
        return await done(f"কোয়াইট আওয়ার চালু: {window[0]} - {window[1]} (ঢাকা)।", "hub|quiet")
    if kind in {"follow_url", "alert_link"}:
        url = parse_url(text)
        if not url: return await bad("http:// বা https:// দিয়ে শুরু হওয়া একটা লিংক দিন।")
        await store.put(kind, url); return await done("লিংক সেভ হয়েছে।", "hub|links")
    if kind == "follow_label":
        label = " ".join(text.split())
        if not 1 <= len(label) <= 40: return await bad("১ থেকে ৪০ অক্ষরের লেখা দিন।")
        await store.put("follow_label", label); return await done("লেখা সেভ হয়েছে।", "hub|links")
    if kind == "coin_add":
        parsed = parse_coin_line(text)
        if not parsed: return await bad("এভাবে লিখুন: SOL 5  বা  SOL 5 -8")
        base, step, flash = parsed; symbol = f"{base}/USDT"
        if await hub_market.fetch_snapshot(symbol) is None: return await bad(f"{symbol} এর দাম পাওয়া যায়নি। কয়েনের নাম ঠিক আছে কিনা দেখুন।")
        await store.execute("INSERT INTO hub_coins(symbol,step,flash_limit) VALUES($1,$2,$3) ON CONFLICT(symbol) DO UPDATE SET step=EXCLUDED.step, flash_limit=EXCLUDED.flash_limit, last_milestone=NULL, last_price=NULL", symbol, step, flash)
        return await done(f"{symbol} যোগ হয়েছে: ধাপ ${step:g}, ফ্ল্যাশ {flash:g}%। প্রথম দামটা বেসলাইন হিসেবে ধরা হবে, তাই এখনই অ্যালার্ট যাবে না।", "hub|coins")
    if kind == "cstep":
        try: step = float(ascii_digits(text))
        except ValueError: return await bad("একটা সংখ্যা দিন, যেমন 500")
        if step <= 0: return await bad("ধাপ শূন্যের বেশি হতে হবে।")
        await store.execute("UPDATE hub_coins SET step=$2, last_milestone=NULL, last_price=NULL WHERE symbol=$1", arg, step)
        return await done(f"{arg} এর ধাপ এখন ${step:g}। বেসলাইন নতুন করে ধরা হবে।", "hub|coins")
    if kind == "cflash":
        value = parse_flash(text)
        if value is False: return await bad("যেমন -7 লিখুন, বন্ধ করতে off।")
        await store.execute("UPDATE hub_coins SET flash_limit=$2 WHERE symbol=$1", arg, value)
        return await done(f"{arg} ফ্ল্যাশ ক্র্যাশ: {'বন্ধ' if value is None else f'{value:g}%'}।", "hub|coins")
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
        if not perms.ok: await HUB.mark_lost("বট অ্যাডমিন নেই বা Post Messages পারমিশন নেই")
        elif perms.warnings(): await HUB.notify_admins("ℹ️ পারমিশন বদলেছে।\n" + "\n".join(perms.warnings()), key="perm-warn", every=3600)


async def watch_channel() -> None:
    """Every 10 minutes: notice a lost channel, and quietly recover when the bot is an admin again."""
    store = await HUB.ensure_store()
    if store is None or HUB.bot is None: return
    state = await channel_state(store)
    if not state["channel_id"] or state["channel_status"] not in {"active", "lost"}: return
    perms = await check_permissions(HUB.bot, int(state["channel_id"]))
    if state["channel_status"] == "active":
        if perms.error and "chat not found" not in perms.error.lower() and "forbidden" not in perms.error.lower(): return   # network hiccup: judge next time
        if not perms.ok: await HUB.mark_lost(perms.error or "বট অ্যাডমিন নেই বা Post Messages পারমিশন নেই")
        elif perms.warnings(): await HUB.notify_admins("ℹ️ পারমিশন কম আছে।\n" + "\n".join(perms.warnings()), key="perm-warn", every=24 * 3600)
    elif perms.ok:
        await activate(store)
        await HUB.notify_admins("✅ বট আবার চ্যানেলে অ্যাডমিন, পোস্ট আবার শুরু হয়েছে।\n" + success_text(state, perms))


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
