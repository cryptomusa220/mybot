"""Telegram bot: menus, settings and running sign up jobs.

Start with:  python bot.py   (or the start scripts for Windows)
"""
import asyncio
import html
import logging
import os
import platform
import re
import socket
import sys
import time
from logging.handlers import RotatingFileHandler

import httpx
from dotenv import load_dotenv
from playwright.async_api import async_playwright
from telegram import (BotCommand, CopyTextButton, InlineKeyboardButton as B,
                      InlineKeyboardMarkup as M, Update)
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

import browser as br
import gemini
import store
import imap_otp
import userdata as pf
from agent import SignupJob, domain_of

load_dotenv(store.BASE_DIR / ".env")
TOKEN = os.getenv("BOT_TOKEN", "").strip()
ALLOWED = {int(x) for x in re.split(r"[,\s]+", os.getenv("ALLOWED_USER_IDS", "")) if x.strip().isdigit()}
HEADLESS = os.getenv("HEADLESS", "true").strip().lower() not in ("0", "false", "no")
VERSION = "3.9"
PROXY_CHECK_EVERY = 3600   # seconds between automatic proxy health checks
PROXY_COOLDOWN_SECONDS = int(os.getenv("PROXY_COOLDOWN_SECONDS", str(6 * 3600)) or 6 * 3600)
DEAD_STRIKES = 2   # consecutive multi-retry failed rounds before deleting a proxy as dead
MAX_STEPS = int(os.getenv("MAX_STEPS", "40") or 40)
ANSWER_TIMEOUT = 600  # seconds the bot waits for a code / answer
# Short-lived notices are deleted after this many seconds (0 = never). Sign up results always stay.
AUTO_DELETE = int(os.getenv("AUTO_DELETE_SECONDS", "5") or 0)
INFO_DELETE = max(AUTO_DELETE * 3, 15) if AUTO_DELETE else 0   # test results you need to read

# ---------------------------------------------------------------- logging
store.DATA_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[RotatingFileHandler(store.DATA_DIR / "bot.log", maxBytes=2_000_000,
                                  backupCount=3, encoding="utf-8")]
    + ([logging.StreamHandler(sys.stdout)] if sys.stdout else []),
)
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (ValueError, OSError):
        pass
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CARD_FIELDS = ("card_number", "card_expiry", "card_exp_month", "card_exp_year", "card_cvv", "zip_code")
PROFILE_FIELDS = ("first_name", "last_name", "name", "dob", "password", "username", "phone", "referral_code") + CARD_FIELDS
PROFILE_PROMPT = (
    "👤 <b>Profile Details</b>\n"
    "Most sites ask for these. Send them in this format:\n\n"
    "<code>First name: John\n"
    "Last name: Smith\n"
    "Date of birth: 15/08/1998\n"
    "Password: MyPass@2025</code>\n\n"
    "• Date format: <b>DD/MM/YYYY</b>\n"
    "• Password is optional. If omitted, you will be asked when the site needs it.\n"
    "• Your message is deleted after it is read."
)
ID_PHOTO_PROMPT = (
    "🪪 <b>ID Photo (Optional — Backup Pool)</b>\n"
    "Send an ID photo to add &amp; use for this sign up, or tap <b>Use ready ID photo</b>.\n\n"
    "• Failed photos go on a <b>5-day cooldown</b> and the bot auto-switches to your backup photos (up to 3 tries).\n"
    "• Tap <b>Skip</b> if not needed."
)

CARD_PROMPT = (
    "💳 <b>Virtual / Credit Card Details (Optional)</b>\n"
    "If the site asks to confirm your age with a credit card, send:\n\n"
    "<code>Card number: 4111111111111111\n"
    "Expiry: 08/28\n"
    "CVV: 123\n"
    "ZIP code: 10001</code>\n\n"
    "• Expiry format: <b>MM/YY</b> (or MM/YYYY)\n"
    "• Tap <b>Skip</b> if not needed.\n"
    "• Your message is deleted immediately after it is read."
)
REFERRAL_PROMPT = (
    "🎁 <b>Referral / Invite Code (Optional)</b>\n"
    "Send the referral / invite code to redeem after sign up (just the code, e.g. <code>ABC123</code>).\n\n"
    "• Tap <b>Skip</b> if not needed."
)


def esc(s) -> str:
    return html.escape(str(s or ""))


# ---------------------------------------------------------------- keyboards

def verify_method_active() -> str:
    vm = str(store.get("verify_method") or "id_photo")
    return vm if vm in ("id_photo", "card") else "id_photo"


def kb_main():
    auto_d = store.get("auto_saved_details")
    vm = verify_method_active()
    vm_label = "🪪 ID Photo" if vm == "id_photo" else "💳 Virtual Card"
    return M([
        [B("🚀 New Sign Up", callback_data="su:new")],
        [B(f"⚡ Auto Saved Details: {'On' if auto_d else 'Off'}", callback_data="auto_details:toggle")],
        [B(f"🛡 Verify: {vm_label}", callback_data="verify:menu"), B("🌐 Proxy / IP", callback_data="proxy:menu")],
        [B("🔑 Gemini API Key", callback_data="key:menu"), B("🤖 Models", callback_data="model:menu")],
        [B("📬 Auto Gmail OTP", callback_data="gmailotp:menu"), B("📧 Backup Emails", callback_data="email:menu")],
        [B("📚 Recipes", callback_data="rec:menu"), B("📝 Site Guides", callback_data="guide:menu")],
        [B("📁 Saved Accounts", callback_data="acc:menu"), B("📊 Status", callback_data="status")],
        [B("❓ Help", callback_data="help")],
    ])


def kb_back():
    return M([[B("◀️ Main Menu", callback_data="menu")]])


def kb_job():
    return M([[B("⛔ Cancel Sign Up", callback_data="job:cancel")]])


# ---------------------------------------------------------------- helpers

# Chat cleanliness: only one menu and one input prompt are visible at a time, notices
# disappear by themselves, and sign up results stay.
MENU_MSGS: dict[int, list[int]] = {}
PROMPT_MSGS: dict[int, int] = {}
DELETE_TASKS: dict[tuple[int, int], asyncio.Task] = {}


async def _delete_later(bot, chat_id: int, msg_id: int, seconds: int):
    try:
        await asyncio.sleep(seconds)
        await bot.delete_message(chat_id, msg_id)
    except asyncio.CancelledError:
        pass
    except Exception:  # noqa: BLE001 - already deleted or too old
        pass
    finally:
        DELETE_TASKS.pop((chat_id, msg_id), None)


def delete_later(msg, seconds: int | None = None):
    seconds = AUTO_DELETE if seconds is None else seconds
    if msg is None or not seconds:
        return
    key = (msg.chat_id, msg.message_id)
    DELETE_TASKS[key] = asyncio.get_running_loop().create_task(
        _delete_later(msg.get_bot(), msg.chat_id, msg.message_id, seconds))


def keep(chat_id: int, msg_id: int):
    task = DELETE_TASKS.pop((chat_id, msg_id), None)
    if task:
        task.cancel()


async def delete_now(bot, chat_id: int, ids):
    for mid in ids:
        if not mid:
            continue
        keep(chat_id, mid)
        try:
            await bot.delete_message(chat_id, mid)
        except Exception:  # noqa: BLE001
            pass


async def clear_screen(bot, chat_id: int, except_id: int | None = None):
    """Remove the previous menus and input prompt."""
    ids = [m for m in MENU_MSGS.pop(chat_id, []) if m != except_id]
    p = PROMPT_MSGS.pop(chat_id, None)
    if p and p != except_id:
        ids.append(p)
    await delete_now(bot, chat_id, ids)


async def reply(update: Update, text: str, kb=None, edit: bool = False, kind: str = "menu",
                seconds: int | None = None):
    """Show a message.

    kind="menu"   stays until the next menu replaces it (edited in place for button presses)
    kind="prompt" asks for input; removed as soon as the user answers
    kind="temp"   a notice, deleted after AUTO_DELETE seconds
    """
    chat = update.effective_chat
    bot = update.get_bot()
    if kind == "menu" and edit and update.callback_query and update.callback_query.message:
        m = update.callback_query.message
        edited = True
        try:
            await update.callback_query.edit_message_text(
                text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)
        except BadRequest as e:
            # "not modified" is fine; anything else (e.g. a photo result) -> send a new menu instead
            edited = "not modified" in str(e).lower()
        if edited:
            keep(chat.id, m.message_id)          # a notice turned into a menu must not vanish
            await clear_screen(bot, chat.id, except_id=m.message_id)
            MENU_MSGS[chat.id] = [m.message_id]
            return m
    msg = await chat.send_message(text, parse_mode=ParseMode.HTML, reply_markup=kb,
                                  disable_web_page_preview=True)
    if kind == "menu":
        await clear_screen(bot, chat.id)
        MENU_MSGS[chat.id] = [msg.message_id]
    elif kind == "prompt":
        await clear_screen(bot, chat.id)
        PROMPT_MSGS[chat.id] = msg.message_id
    else:
        delete_later(msg, seconds)
    return msg


def allowed(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id in ALLOWED)


async def deny(update: Update):
    uid = update.effective_user.id if update.effective_user else "?"
    if not ALLOWED:
        text = (f"⚙️ <b>Setup required</b>\nYour Telegram ID: <code>{uid}</code>\n\n"
                f"Add this line to the <b>.env</b> file in the bot folder:\n"
                f"<code>ALLOWED_USER_IDS={uid}</code>\nThen restart the bot.")
    else:
        text = f"⛔ You are not authorized to use this bot.\nYour ID: <code>{uid}</code>"
    if update.callback_query:
        await update.callback_query.answer()
    if update.effective_chat:
        await update.effective_chat.send_message(text, parse_mode=ParseMode.HTML)


def device_label() -> str:
    if sys.platform.startswith("win"):
        return "💻 Windows PC"
    mach = (platform.machine() or "").lower()
    if (
        "termux" in os.environ.get("PREFIX", "").lower()
        or os.path.exists("/data/data/com.termux")
        or "arm" in mach
        or "aarch64" in mach
    ):
        return "📱 Phone (Termux)"
    if sys.platform == "darwin":
        return "💻 macOS"
    return "🖥 Linux"


def status_text() -> str:
    s = store.load()
    proxy = store.active_proxy_string()
    return (
        "📊 <b>Status</b>\n"
        f"📲 Device: <b>{device_label()}</b>\n"
        f"🔑 API key: {'✅ Configured' if s['gemini_api_key'] else '❌ Not set'}\n"
        f"🤖 Main model: <code>{esc(s['main_model']) or 'Not set'}</code>\n"
        f"🛟 Backup model: <code>{esc(s['backup_model']) or 'Not set'}</code>\n"
        f"🌐 Proxy: {esc(br.mask_proxy(proxy)) if proxy else 'Off (direct connection)'}\n"
        f"🛡 Verify mode: <b>{'🪪 ID Photo' if s.get('verify_method', 'id_photo') == 'id_photo' else '💳 Virtual Card'}</b>\n"
        f"🪪 ID Photos: {sum(1 for x in store.list_id_photos(s) if store.id_photo_cooldown_remaining(x, s) == 0)}/{len(store.list_id_photos(s))} ready (5d cooldown) | "
        f"💳 Cards: {sum(1 for c in store.list_cards(s) if store.card_cooldown_remaining(c, s) == 0)}/{len(store.list_cards(s))} ready (10d cooldown)\n"
        f"📧 Backup Emails: {store.email_stats()['unused']} ready / {store.email_stats()['total']} total\n"
        f"📬 Auto Gmail OTP: {'✅ On (' + esc(s['gmail_address']) + ')' if (s.get('gmail_address') and s.get('gmail_app_password') and s.get('gmail_auto_otp', True)) else ('⏸ Off' if s.get('gmail_address') else '❌ Not set')}\n"
        f"📚 Recipes: {len(store.list_recipes())} saved, {'enabled' if s['use_recipes'] else 'disabled'}\n"
        f"🖥 Browser: {'Headless (hidden)' if HEADLESS else 'Visible window'}\n"
        f"⚡ Auto saved details: {'✅ On (email only → instant start)' if s.get('auto_saved_details') else '⛔ Off (manual)'}\n"
        f"🏷 Version: {VERSION}"
    )


def main_text() -> str:
    return "🏠 <b>Main Menu</b>\n\n" + status_text()


HELP = (
    "❓ <b>Getting Started</b>\n\n"
    "1. <b>🔑 Gemini API Key</b>: add your key (free at aistudio.google.com/apikey).\n"
    "2. <b>🤖 Models</b>: open the model list, tap 📋 to copy a model name, then tap "
    "<b>Set Main Model</b> and paste it. Optionally set a backup model; it is used automatically "
    "when the main model hits its rate limit.\n"
    "3. <b>🚀 New Sign Up</b>: send the link, the email address and the profile details "
    "(name, date of birth, optional password), add optional instructions or a reference screenshot, "
    "then tap Start.\n"
    "4. When a verification code is needed, the bot will ask for it. A screenshot is sent when "
    "the sign up finishes.\n\n"
    "<b>Profile format</b>:\n"
    "<code>First name: John\nLast name: Smith\nDate of birth: 15/08/1998\nPassword: MyPass@2025</code>\n\n"
    "You can also send a link directly to start a sign up.\n\n"
    "Commands: /menu /signup /cancel /models /proxy /status /myid"
)


# ---------------------------------------------------------------- Gemini with fallback

def make_think(progress):
    async def think(system, parts):
        s = store.load()
        key = s["gemini_api_key"]
        models = [m for m in (s["main_model"], s["backup_model"]) if m]
        last = None
        for i, model in enumerate(models):
            for attempt in range(3):
                try:
                    return await gemini.generate_json(key, model, system, parts)
                except gemini.GeminiError as e:
                    last = e
                    log.warning("Gemini %s: %s", model, e)
                    if e.status in (500, 502, 503, 504) and attempt < 2:
                        await asyncio.sleep(4)
                        continue
                    if e.rate_limited and i == len(models) - 1 and attempt < 2:
                        await progress("⏳ Gemini rate limit reached. Retrying in 30 seconds")
                        await asyncio.sleep(30)
                        continue
                    break
                except httpx.HTTPError as e:
                    last = e
                    await asyncio.sleep(4)
            if i < len(models) - 1:
                await progress(f"🛟 Main model unavailable. Switching to backup ({models[i + 1]})")
        raise RuntimeError(f"Gemini is unavailable: {last}")
    return think


# ---------------------------------------------------------------- commands

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    context.user_data["await"] = None
    await reply(update, main_text(), kb_main())


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_chat.send_message(
        f"Your Telegram ID: <code>{update.effective_user.id}</code>", parse_mode=ParseMode.HTML)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    await reply(update, status_text(), kb_back())


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    context.user_data["await"] = None
    context.user_data.pop("su", None)
    job = context.application.bot_data.get("job")
    if job and not job["task"].done():
        job["task"].cancel()
        await reply(update, "⛔ Cancelling the running sign up…", kind="temp")
    else:
        await reply(update, "Cancelled.", kb_main())


async def cmd_signup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    await start_signup_flow(update, context)


async def cmd_models(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    await show_model_list(update, context)


async def cmd_proxy_number(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/useproxy N, /testproxy N, /delproxy N"""
    if not allowed(update):
        return await deny(update)
    cmd = update.message.text.split()[0].lstrip("/").split("@")[0].lower()
    proxies = store.get("proxies")
    try:
        i = int(context.args[0]) - 1
        raw = proxies[i]
        if i < 0:
            raise IndexError
    except (IndexError, ValueError):
        await reply(update, f"Usage: <code>/{cmd} 3</code> (a number from 1 to {len(proxies)})", kind="temp",
                    seconds=INFO_DELETE)
        return
    if cmd == "useproxy":
        store.clear_proxy_cooldown(raw)
        store.set("active_proxy", i)
        await reply(update, f"✅ Proxy {i + 1} is now active.", kind="temp")
    elif cmd == "testproxy":
        await proxy_test(update, context, i)
    else:
        store.remove_proxies([raw])
        await reply(update, f"🗑 Proxy {i + 1} deleted.", kind="temp")


async def cmd_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    await send_accounts_file(update, context)


async def cmd_proxy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    await show_proxy_menu(update, context)


# ---------------------------------------------------------------- API key

async def show_key_menu(update, context, edit=True):
    key = store.get("gemini_api_key")
    shown = f"<code>{esc(key[:6])}…{esc(key[-4:])}</code>" if key else "❌ Not set"
    text = ("🔑 <b>Gemini API Key</b>\n\n"
            f"Current key: {shown}\n\n"
            "Get a key at aistudio.google.com/apikey")
    kb = M([[B("✏️ Set / Change Key", callback_data="key:set")],
            [B("🗑 Remove Key", callback_data="key:del")],
            [B("◀️ Main Menu", callback_data="menu")]])
    await reply(update, text, kb, edit)


async def handle_key_text(update, context, text):
    try:
        await update.message.delete()   # don't leave the key sitting in the chat
    except BadRequest:
        pass
    msg = await reply(update, "⏳ Verifying key…", kind="prompt")
    try:
        models = await gemini.list_models(text.strip())
    except (gemini.GeminiError, httpx.HTTPError) as e:
        await msg.edit_text(f"❌ Invalid key: {esc(e)}\n\nSend another key or /cancel", parse_mode=ParseMode.HTML)
        return
    PROMPT_MSGS.pop(msg.chat_id, None)
    delete_later(msg, INFO_DELETE)
    store.set("gemini_api_key", text.strip())
    context.application.bot_data["models_cache"] = models
    context.user_data["await"] = None
    usable = sum(1 for m in models if gemini.describe_model(m)[0])
    await msg.edit_text(
        "✅ Key saved. Your message was deleted for security.\n"
        f"{len(models)} models available, {usable} suitable for sign ups.",
        reply_markup=M([[B("📋 View Model List", callback_data="model:list")],
                        [B("◀️ Main Menu", callback_data="menu")]]))


# ---------------------------------------------------------------- models

async def show_model_menu(update, context, edit=True):
    s = store.load()
    text = ("🤖 <b>Models</b>\n\n"
            f"Main model: <code>{esc(s['main_model']) or 'Not set'}</code>\n"
            f"Backup model: <code>{esc(s['backup_model']) or 'Not set'}</code>\n"
            "<i>The backup is used automatically when the main model hits a limit.</i>\n\n"
            "<b>Which model to use</b>\n"
            "• <b>flash</b>: recommended main model, fast and accurate\n"
            "• <b>flash-lite</b>: fastest, highest free limits; simple sites or backup\n"
            "• <b>pro</b>: most capable but slower, lower free limits; complex sites\n"
            "• <b>preview</b> models may be discontinued at any time")
    kb = M([[B("📋 Model List", callback_data="model:list")],
            [B("⭐ Set Main Model", callback_data="model:set_main"),
             B("🛟 Set Backup", callback_data="model:set_backup")],
            [B("🧪 Test Models", callback_data="model:test"),
             B("🚫 Remove Backup", callback_data="model:clear_backup")],
            [B("◀️ Main Menu", callback_data="menu")]])
    await reply(update, text, kb, edit)


async def fetch_models(context, force=False):
    key = store.get("gemini_api_key")
    if not key:
        raise gemini.GeminiError("Please set a Gemini API key first")
    cache = context.application.bot_data.get("models_cache")
    if cache and not force:
        return cache
    models = await gemini.list_models(key)
    context.application.bot_data["models_cache"] = models
    return models


async def show_model_list(update, context):
    chat = update.effective_chat
    try:
        models = await fetch_models(context, force=True)
    except (gemini.GeminiError, httpx.HTTPError) as e:
        await reply(update, f"❌ {esc(e)}", M([[B("🔑 API Key", callback_data="key:menu")]]), kind="temp",
                    seconds=INFO_DELETE)
        return
    await clear_screen(update.get_bot(), chat.id)
    sent = []
    good, bad = [], []
    for m in models:
        ok, note = gemini.describe_model(m)
        (good if ok else bad).append((gemini.short_name(m["name"]), note))
    good.sort(key=lambda x: x[0], reverse=True)

    lines = ["📋 <b>Available Models</b>",
             "Tap a name, or a 📋 button below, to copy it.", "",
             f"✅ <b>Suitable for sign ups ({len(good)})</b>"]
    lines += [f"<code>{esc(n)}</code>\n   {esc(note)}" for n, note in good]
    lines += ["", f"⛔ <b>Not suitable ({len(bad)})</b>"]
    lines += [f"<code>{esc(n)}</code>" for n, _ in sorted(bad)]

    chunk = ""
    for line in lines:
        if len(chunk) + len(line) > 3800:
            sent.append(await chat.send_message(chunk, parse_mode=ParseMode.HTML))
            chunk = ""
        chunk += line + "\n"
    rows = [[B(f"📋 {n}", copy_text=CopyTextButton(text=n))] for n, _ in good[:40]]
    rows.append([B("⭐ Set Main Model", callback_data="model:set_main"),
                 B("🛟 Set Backup", callback_data="model:set_backup")])
    rows.append([B("◀️ Main Menu", callback_data="menu")])
    sent.append(await chat.send_message(chunk, parse_mode=ParseMode.HTML, reply_markup=M(rows)))
    MENU_MSGS[chat.id] = [m.message_id for m in sent]


async def handle_model_text(update, context, text, slot):
    name = gemini.short_name(text.strip().strip("`").strip())
    msg = await reply(update, f"⏳ Testing <code>{esc(name)}</code>…", kind="prompt")
    try:
        models = await fetch_models(context)
        names = {gemini.short_name(m["name"]) for m in models}
        if name not in names:
            await msg.edit_text("❌ No model with this name is available for your key. "
                                "Copy a name from the list and send it again, or /cancel",
                                reply_markup=M([[B("📋 Model List", callback_data="model:list")]]))
            return
        await gemini.quick_test(store.get("gemini_api_key"), name)
    except (gemini.GeminiError, httpx.HTTPError) as e:
        await msg.edit_text(f"❌ This model is not working: {esc(e)}\nSend another model name, or /cancel",
                            parse_mode=ParseMode.HTML)
        return
    store.set("main_model" if slot == "main" else "backup_model", name)
    context.user_data["await"] = None
    PROMPT_MSGS.pop(msg.chat_id, None)
    delete_later(msg, INFO_DELETE)
    label = "Main model" if slot == "main" else "Backup model"
    await msg.edit_text(f"✅ {label} set to <code>{esc(name)}</code>", parse_mode=ParseMode.HTML,
                        reply_markup=M([[B("🤖 Models", callback_data="model:menu")],
                                        [B("◀️ Main Menu", callback_data="menu")]]))


async def test_models(update, context):
    s = store.load()
    lines = ["🧪 <b>Model Test</b>"]
    for label, name in (("Main", s["main_model"]), ("Backup", s["backup_model"])):
        if not name:
            lines.append(f"{label}: not set")
            continue
        try:
            await gemini.quick_test(s["gemini_api_key"], name)
            lines.append(f"{label}: <code>{esc(name)}</code> ✅ Working")
        except (gemini.GeminiError, httpx.HTTPError) as e:
            lines.append(f"{label}: <code>{esc(name)}</code> ❌ {esc(str(e)[:150])}")
    await reply(update, "\n".join(lines), M([[B("🤖 Models", callback_data="model:menu")]]),
                kind="temp", seconds=INFO_DELETE)


# ---------------------------------------------------------------- proxies

PROXIES_PER_PAGE = 10


def fmt_cooldown(seconds: int) -> str:
    """Human-readable remaining cooldown, e.g. '9d 23h', '5h 42m', or '12m'."""
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    mins = (rem + 59) // 60
    if mins == 60:
        hours += 1
        mins = 0
    if hours >= 24:
        days, rem_h = divmod(hours, 24)
        return f"{days}d {rem_h}h" if rem_h else f"{days}d"
    if hours and mins:
        return f"{hours}h {mins}m"
    if hours:
        return f"{hours}h"
    return f"{max(1, mins)}m" if seconds else "0m"


def has_valid_location(info) -> bool:
    """True only when lookup returned both an IP and a country/location."""
    return isinstance(info, dict) and bool(str(info.get("ip") or "").strip()) and bool(str(info.get("country") or "").strip())


def is_us_info(info) -> bool:
    """Return True only when the IP lookup confirms United States with a valid IP."""
    if not has_valid_location(info):
        return False
    country = str(info.get("country") or "").strip().lower()
    return country in ("us", "usa", "united states", "united states of america")


async def check_proxy_reliable(pw, raw: str, retries: int = 3, delay: float = 4.0) -> tuple[str, dict | None]:
    """Verify a proxy with multiple retries so temporary hiccups never falsely mark it dead.

    Returns:
      ("us", info)     - working US proxy with valid IP & location
      ("non_us", info) - working proxy confirmed outside the US
      ("dead", None)   - failed connection or missing IP/location on all retries
    """
    parsed = br.parse_proxy(raw)
    for attempt in range(retries):
        try:
            info = await br.check_ip(pw, parsed)
            if has_valid_location(info):
                if is_us_info(info):
                    return "us", info
                return "non_us", info
        except Exception:  # noqa: BLE001
            pass
        if attempt + 1 < retries:
            await asyncio.sleep(delay)
    return "dead", None


async def check_many_reliable(pw, raws: list[str], retries: int = 3, delay: float = 4.0,
                              concurrency: int = 6) -> dict[str, tuple[str, dict | None]]:
    """Test many proxies concurrently, retrying any failure before declaring it dead."""
    sem = asyncio.Semaphore(concurrency)
    out: dict[str, tuple[str, dict | None]] = {}

    async def one(raw: str):
        async with sem:
            try:
                out[raw] = await check_proxy_reliable(pw, raw, retries=retries, delay=delay)
            except Exception:  # noqa: BLE001
                out[raw] = ("dead", None)

    await asyncio.gather(*(one(r) for r in raws))
    return out


async def show_proxy_menu(update, context, edit=False, page: int | None = None):
    s = store.load()
    proxies, active = s["proxies"], s["active_proxy"]
    now = time.time()
    total = len(proxies)
    total_pages = max(1, (total + PROXIES_PER_PAGE - 1) // PROXIES_PER_PAGE)
    if page is None:
        default_page = (active // PROXIES_PER_PAGE) if (active is not None and 0 <= active < total) else 0
        page = context.user_data.get("proxy_page", default_page)
    page = max(0, min(int(page), total_pages - 1))
    context.user_data["proxy_page"] = page

    ready_count = sum(1 for p in proxies if store.proxy_cooldown_remaining(p, s, now) == 0)
    cd_count = total - ready_count
    lines = [f"🌐 <b>Proxy / IP</b> (v{VERSION})", ""]
    lines.append("Current connection: " + (f"Proxy {active + 1}" if active is not None and active < total
                                            else "🏠 Direct (no proxy)"))
    lines.append(f"Saved proxies: {total} US ({ready_count} ready, {cd_count} on 6h cooldown)")
    lines.append(f"Auto switch: {'✅ On (always uses a working US proxy)' if s.get('auto_switch') else '⛔ Off'}")
    if s.get("last_proxy_check"):
        lines.append(f"Last health check: {esc(s['last_proxy_check'])}")
    lines.append("")
    if proxies:
        lines.append("✅ = active, 🔴 = ready, ⏳ = 6h cooldown. Dead IPs are re-checked multiple times before removal.")
    else:
        lines.append("No proxies saved.")
    rows = []
    start = page * PROXIES_PER_PAGE
    end = min(start + PROXIES_PER_PAGE, total)
    for i in range(start, end):
        rem = store.proxy_cooldown_remaining(proxies[i], s, now)
        if rem > 0:
            btn_label = f"⏳ Use {i + 1} ({fmt_cooldown(rem)})"
        elif i == active:
            btn_label = f"✅ Use {i + 1}"
        else:
            btn_label = f"🔴 Use {i + 1}"
        rows.append([B(btn_label, callback_data=f"proxy:use:{i}"),
                     B(f"🧪 Test {i + 1}", callback_data=f"proxy:test:{i}"),
                     B(f"🗑 {i + 1}", callback_data=f"proxy:del:{i}")])
    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(B("◀️ Prev", callback_data=f"proxy:page:{page - 1}"))
        nav.append(B(f"📄 {page + 1}/{total_pages}", callback_data="proxy:noop"))
        if page < total_pages - 1:
            nav.append(B("Next ▶️", callback_data=f"proxy:page:{page + 1}"))
        rows.append(nav)
    rows.append([B("➕ Add Proxies", callback_data="proxy:add"),
                 B("🧪 Test All", callback_data="proxy:testall")])
    rows.append([B("🔁 Auto Switch: " + ("On" if s.get("auto_switch") else "Off"), callback_data="proxy:auto"),
                 B("🔒 Block Direct IP: " + ("On" if s.get("require_proxy", False) else "Off"), callback_data="proxy:req")])
    rows.append([B("🏠 Disable Proxy", callback_data="proxy:off"),
                 B("🔎 Check Current IP", callback_data="proxy:ip")])
    rows.append([B("◀️ Main Menu", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit)


async def notify_removed(bot, chat_ids, removed: list[str], reason: str):
    """Tell the user which confirmed dead or non-US proxies were deleted automatically."""
    if not removed:
        return
    lines = [f"🗑 <b>Removed {len(removed)} proxy(s)</b> ({reason})", ""]
    lines += [f"❌ <code>{esc(br.mask_proxy(p))}</code>" for p in removed[:40]]
    if len(removed) > 40:
        lines.append(f"… and {len(removed) - 40} more")
    left = len(store.get("proxies"))
    lines += ["", f"{left} US proxy(s) remaining." if left else "⚠️ No proxies remaining."]
    for cid in chat_ids:
        try:
            delete_later(await bot.send_message(cid, "\n".join(lines), parse_mode=ParseMode.HTML),
                         INFO_DELETE * 2)
        except Exception:  # noqa: BLE001
            pass


async def check_and_clean(pw, use_strikes: bool = True, retries: int = 3, delay: float = 4.0) -> tuple[int, list[str], int]:
    """Test every proxy with retries. Returns (working_us, removed, warning_count).

    Confirmed non-US proxies are removed immediately.
    Proxies that fail all retries get a strike and are only deleted as dead after DEAD_STRIKES
    consecutive failed check rounds (or immediately if use_strikes=False).
    """
    proxies = store.get("proxies")
    if not proxies:
        return 0, [], 0
    results = await check_many_reliable(pw, proxies, retries=retries, delay=delay)
    removed, warnings, working = [], 0, 0
    for p in proxies:
        status, _info = results.get(p, ("dead", None))
        if status == "us":
            working += 1
            store.reset_proxy_fail(p)
        elif status == "non_us":
            removed.append(p)
        else:
            if use_strikes:
                strikes = store.record_proxy_fail(p)
                if strikes >= DEAD_STRIKES:
                    removed.append(p)
                else:
                    warnings += 1
            else:
                removed.append(p)
    if removed:
        store.remove_proxies(removed)
    store.set("last_proxy_check", time.strftime("%Y-%m-%d %H:%M"))
    return working, removed, warnings


async def test_all_proxies(update, context):
    proxies = store.get("proxies")
    if not proxies:
        await reply(update, "No proxies saved.", kind="temp")
        return
    msg = await reply(update, f"⏳ Testing {len(proxies)} proxies (3 retries each, US only)…", kind="temp", seconds=0)
    working, removed, warnings = await check_and_clean(
        context.application.bot_data["pw"], use_strikes=True, retries=3, delay=3.0
    )
    summary = f"🧪 Test complete: ✅ {working} US working, 🗑 {len(removed)} dead/non-US removed."
    if warnings:
        summary += f"\n⚠️ {warnings} proxy(s) temporarily unreachable — kept for re-check on next cycle."
    await msg.edit_text(summary, reply_markup=M([[B("🌐 Proxy Menu", callback_data="proxy:menu")]]))
    delete_later(msg, INFO_DELETE)
    await notify_removed(update.get_bot(), [update.effective_chat.id], removed, "confirmed dead or non-US")


async def proxy_maintenance(app: Application):
    """Every hour: multi-retry check of all proxies; only delete dead ones after consecutive failed rounds."""
    await asyncio.sleep(60)
    while True:
        try:
            job = app.bot_data.get("job")
            if store.get("proxies") and not (job and not job["task"].done()):
                working, removed, warnings = await check_and_clean(
                    app.bot_data["pw"], use_strikes=True, retries=3, delay=5.0
                )
                log.info("Hourly proxy check: %s US working, %s removed, %s pending re-check",
                         working, len(removed), warnings)
                await notify_removed(app.bot, ALLOWED, removed, "hourly check: confirmed dead or non-US")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("proxy maintenance failed")
        await asyncio.sleep(PROXY_CHECK_EVERY)


async def pick_working_proxy(pw, progress):
    """Decide the connection for a sign up. Returns (raw, parsed, ip_info, removed).

    - Proxies on 6-hour cooldown are skipped until ready.
    - Confirmed non-US proxies are removed immediately.
    - Connection/location failures are retried before skipping, and only deleted after DEAD_STRIKES.
    """
    s = store.load()
    proxies = list(s["proxies"])
    active = store.active_proxy_string()
    auto = s.get("auto_switch")
    if not proxies or (not active and not auto):
        if s.get("require_proxy", False):
            raise RuntimeError(
                "No proxy is active (Block Direct IP is On). Select a proxy or turn on Auto Switch in 🌐 Proxy / IP — "
                "blocked direct Wi-Fi/mobile connection to protect your IP."
            )
        return None, None, None, []

    now = time.time()
    start = proxies.index(active) if active in proxies else 0
    order = proxies[start:] + proxies[:start]
    ready = [p for p in order if store.proxy_cooldown_remaining(p, s, now) == 0]

    if not ready:
        soonest = store.soonest_available_proxy(s)
        if soonest:
            idx, rem = soonest
            raise RuntimeError(
                f"All saved proxies are on 6-hour cooldown. Proxy {idx + 1} will be ready in "
                f"{fmt_cooldown(rem)}. The sign up was not started on your direct connection."
            )
        raise RuntimeError("No proxies available. The sign up was not started on your direct connection.")

    if not auto:
        cand = ready[0]
        if cand != active:
            await progress(
                f"⏳ Proxy {proxies.index(active) + 1} is on cooldown — switching to proxy {proxies.index(cand) + 1}"
            )
        status, info = await check_proxy_reliable(pw, cand, retries=3, delay=3.0)
        if status == "us":
            store.reset_proxy_fail(cand)
            store.set("active_proxy", store.get("proxies").index(cand))
            return cand, br.parse_proxy(cand), info, []
        if status == "non_us":
            store.remove_proxies([cand])
            raise RuntimeError(
                f"The selected proxy is not in the United States ({(info or {}).get('country') or 'unknown'}) "
                "and was removed. The sign up was not started on your direct connection."
            )
        strikes = store.record_proxy_fail(cand)
        if strikes >= DEAD_STRIKES:
            store.remove_proxies([cand])
        raise RuntimeError("The selected proxy has no connection or IP location after retries, so the sign up "
                           "was not started on your direct connection. Turn on Auto Switch or choose another proxy.")

    removed = []
    for i, cand in enumerate(ready):
        if i or cand != active:
            await progress(f"🔁 Trying proxy {proxies.index(cand) + 1} of {len(proxies)}")
        status, info = await check_proxy_reliable(pw, cand, retries=2, delay=2.5)
        if status == "us":
            store.reset_proxy_fail(cand)
            if removed:
                store.remove_proxies(removed)
            store.set("active_proxy", store.get("proxies").index(cand))
            return cand, br.parse_proxy(cand), info, removed
        if status == "non_us":
            removed.append(cand)
            continue
        strikes = store.record_proxy_fail(cand)
        if strikes >= DEAD_STRIKES:
            removed.append(cand)
    if removed:
        store.remove_proxies(removed)
    s_after = store.load()
    soonest = store.soonest_available_proxy(s_after)
    if soonest and soonest[1] > 0:
        idx, rem = soonest
        raise RuntimeError(
            f"No working ready US proxy found right now. Remaining proxies are on 6-hour cooldown — "
            f"Proxy {idx + 1} will be ready in {fmt_cooldown(rem)}. "
            "The sign up was not started on your direct connection."
        )
    raise RuntimeError("None of the ready proxies responded with a working US IP/location right now. "
                       "The sign up was not started on your direct connection.")


async def ip_report(context, raw: str | None) -> str:
    proxy = br.parse_proxy(raw) if raw else None
    info = await br.check_ip(context.application.bot_data["pw"], proxy, HEADLESS)
    where = ", ".join(x for x in (info.get("city"), info.get("region"), info.get("country")) if x)
    org = info.get("org", "")
    return (f"IP: <code>{esc(info.get('ip'))}</code>"
            + (f"\nLocation: {esc(where)}" if where else "")
            + (f"\nProvider: {esc(org)}" if org else ""))


async def proxy_test(update, context, idx):
    proxies = store.get("proxies")
    raw = proxies[idx] if idx is not None and idx < len(proxies) else None
    label = f"Proxy {idx + 1}" if raw else "Direct connection"
    msg = await reply(update, f"⏳ Testing {label}…", kind="temp", seconds=0)
    try:
        text = f"✅ {label} is working.\nWebsites will see:\n" + await ip_report(context, raw)
        if raw:
            store.mark_alive(raw)
            store.reset_proxy_fail(raw)
    except Exception as e:  # noqa: BLE001
        text = f"❌ {label} is not working: {esc(str(e)[:200])}"
        if raw:
            store.mark_dead([raw])
    await msg.edit_text(text, parse_mode=ParseMode.HTML,
                        reply_markup=M([[B("🌐 Proxy Menu", callback_data="proxy:menu")]]))
    delete_later(msg, INFO_DELETE)


async def handle_proxy_text(update, context, text):
    candidates, errors = [], []
    s = store.load()
    existing = set(s["proxies"])
    for line in [x.strip() for x in text.splitlines() if x.strip()]:
        try:
            br.parse_proxy(line)
            if line not in existing and line not in candidates:
                candidates.append(line)
        except ValueError as e:
            errors.append(f"<code>{esc(line[:60])}</code>: {esc(e)}")
    try:
        await update.message.delete()   # contains proxy password
    except BadRequest:
        pass
    context.user_data["await"] = None

    if not candidates:
        out = ["❌ Could not parse:\n" + "\n".join(errors)] if errors else ["Nothing new was added."]
        await reply(update, "\n".join(out),
                    M([[B("🌐 Proxy Menu", callback_data="proxy:menu")]]), kind="temp", seconds=INFO_DELETE)
        return

    msg = await reply(
        update,
        f"⏳ Testing {len(candidates)} proxy(s) with retries (keeping working United States proxies only)…",
        kind="temp", seconds=0,
    )
    results = await check_many_reliable(context.application.bot_data["pw"], candidates, retries=3, delay=3.0)
    kept, dead, non_us = [], [], []
    for p in candidates:
        status, _info = results.get(p, ("dead", None))
        if status == "us":
            kept.append(p)
        elif status == "non_us":
            non_us.append(p)
        else:
            dead.append(p)

    s = store.load()
    for p in kept:
        if p not in s["proxies"]:
            s["proxies"].append(p)
    if s["proxies"] and (s.get("active_proxy") is None or s["active_proxy"] >= len(s["proxies"])):
        s["active_proxy"] = 0
    s["last_proxy_check"] = time.strftime("%Y-%m-%d %H:%M")
    store.save(s)

    out = [
        f"✅ <b>{len(kept)} working US proxy(s) saved.</b> Your message was deleted for security.",
        f"🗑 Auto-removed: {len(dead)} dead, {len(non_us)} non-US.",
        f"🌐 Total US proxies ready: {len(s['proxies'])}",
    ]
    if errors:
        out.append("❌ Could not parse:\n" + "\n".join(errors))
    await msg.edit_text("\n".join(out), parse_mode=ParseMode.HTML,
                        reply_markup=M([[B("🌐 Proxy Menu", callback_data="proxy:menu")]]))
    delete_later(msg, INFO_DELETE)


# ---------------------------------------------------------------- recipes

async def show_recipe_menu(update, context, edit=True):
    recs = store.list_recipes()
    on = store.get("use_recipes")
    lines = ["📚 <b>Recipes</b>",
             "After a successful sign up, the steps are saved for that site. The next sign up on the "
             "same site replays them without AI, and the AI takes over if a step no longer matches.", "",
             f"Status: {'✅ Enabled' if on else '⛔ Disabled'}", ""]
    rows = []
    if recs:
        for i, (domain, n) in enumerate(recs):
            lines.append(f"{i + 1}. {esc(domain)} ({esc(n)})")
            rows.append([B(f"🗑 {i + 1}. {domain[:30]}", callback_data=f"rec:del:{i}")])
    else:
        lines.append("No recipes saved yet.")
    rows.append([B("⛔ Disable Recipes" if on else "✅ Enable Recipes", callback_data="rec:toggle")])
    rows.append([B("◀️ Main Menu", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit)


# ---------------------------------------------------------------- saved accounts

async def show_accounts_menu(update, context, edit=True):
    items = store.list_accounts()
    lines = ["📁 <b>Saved Accounts</b>",
             "Every successful sign up is saved here automatically.", "",
             f"Total: <b>{len(items)}</b>"]
    for a in items[-5:][::-1]:
        lines.append(f"• {esc(a.get('site'))}: {esc(a.get('email'))} ({esc(a.get('created_at'))})")
    rows = []
    if items:
        rows.append([B("📄 Download Accounts File", callback_data="acc:file")])
    rows.append([B("◀️ Main Menu", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit)


def accounts_text(items: list[dict]) -> str:
    out = [f"Saved accounts ({len(items)})", f"Exported {time.strftime('%Y-%m-%d %H:%M')}", "=" * 40, ""]
    for i, a in enumerate(items, 1):
        name = a.get("name") or " ".join(x for x in (a.get("first_name"), a.get("last_name")) if x)
        out += [f"{i}. {a.get('site', '')}",
                f"   Email:         {a.get('email', '')}",
                f"   Name:          {name or '-'}",
                f"   Date of birth: {a.get('dob') or '-'}",
                f"   Created:       {a.get('created_at', '')}",
                ""]
    return "\r\n".join(out)


async def send_accounts_file(update, context):
    items = store.list_accounts()
    if not items:
        await reply(update, "No accounts saved yet.", kind="temp")
        return
    data = accounts_text(items).encode("utf-8-sig")
    await update.effective_chat.send_document(
        document=data, filename=f"accounts_{time.strftime('%Y%m%d_%H%M')}.txt",
        caption=f"📁 {len(items)} saved account(s)")


# ---------------------------------------------------------------- site guides

GUIDE_EXAMPLE = (
    "<code>example.com\n"
    "1. Enter the email and click Continue.\n"
    "2. Enter the verification code and click Continue.\n"
    "3. Enter first name, last name and date of birth, then click Continue.</code>"
)


async def show_guide_menu(update, context, edit=True):
    user = {k.lower(): v for k, v in (store.get("site_guides") or {}).items()}
    builtin = [d for d in store.all_guides() if d not in user]
    lines = ["📝 <b>Site Guides</b>",
             "A guide tells the AI the exact sign up steps for a site, so it does not waste steps "
             "exploring. It is used together with recipes.", ""]
    rows = []
    for i, d in enumerate(sorted(user)):
        lines.append(f"{i + 1}. {esc(d)}")
        rows.append([B(f"👁 {d[:28]}", callback_data=f"guide:view:{i}"),
                     B("🗑", callback_data=f"guide:del:{i}")])
    if builtin:
        lines.append("Built-in: " + esc(", ".join(sorted(builtin))))
    if not user and not builtin:
        lines.append("No guides yet.")
    rows.append([B("➕ Add / Replace Guide", callback_data="guide:add")])
    rows.append([B("◀️ Main Menu", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit)


async def handle_guide_text(update, context, text):
    lines = [x.rstrip() for x in text.strip().splitlines() if x.strip()]
    if len(lines) < 2:
        await reply(update, "❌ Send the site on the first line and the steps below it, for example:\n\n"
                    + GUIDE_EXAMPLE, kind="prompt")
        return
    first = lines[0].strip()
    domain = domain_of(first if "://" in first else "https://" + first)
    if not domain or "." not in domain:
        await reply(update, "❌ The first line must be the site, e.g. <code>example.com</code>", kind="prompt")
        return
    guides = store.get("site_guides") or {}
    guides[domain] = "\n".join(lines[1:])
    store.set("site_guides", guides)
    context.user_data["await"] = None
    await show_guide_menu(update, context, edit=False)
    await reply(update, f"✅ Guide saved for <b>{esc(domain)}</b>.", kind="temp")


# ---------------------------------------------------------------- auto Gmail OTP menu

GMAIL_OTP_SET_PROMPT = (
    "📬 <b>Connect Gmail for Auto OTP</b>\n"
    "Send your <b>Gmail address</b> and <b>16-character App Password</b> on 2 lines:\n\n"
    "<code>mygmail@gmail.com\nabcd efgh ijkl mnop</code>\n\n"
    "<b>How to get an App Password (1 minute):</b>\n"
    "1. Open <code>myaccount.google.com/security</code> and turn on <b>2-Step Verification</b>.\n"
    "2. Open <code>myaccount.google.com/apppasswords</code>, create a new app name (e.g. Bot), and copy the 16-letter password.\n"
    "<i>Your message is deleted immediately after saving.</i>"
)


async def show_gmail_otp_menu(update, context, edit=True):
    s = store.load()
    addr = (s.get("gmail_address") or "").strip()
    has_pwd = bool((s.get("gmail_app_password") or "").strip())
    enabled = bool(s.get("gmail_auto_otp", True))
    configured = bool(addr and has_pwd)
    lines = [
        "📬 <b>Auto Gmail OTP Reader</b>",
        f"Gmail: <code>{esc(addr) if addr else 'Not set'}</code>",
        f"App Password: <b>{'✅ Saved' if has_pwd else '❌ Not set'}</b>",
        f"Auto-read codes: <b>{'✅ On' if (configured and enabled) else ('⏸ Off' if configured else '❌ Not configured')}</b>",
        "",
        "<i>When a site sends a verification code, the bot searches this Gmail inbox automatically for up to 45s and enters the 6-digit code for you (falls back to asking you in Telegram if not found).</i>",
    ]
    rows = [
        [B("✏️ Change Gmail / App Password" if configured else "➕ Connect Gmail (App Password)", callback_data="gmailotp:set")]
    ]
    if configured:
        rows.append([
            B(f"🔄 Auto OTP: {'On' if enabled else 'Off'}", callback_data="gmailotp:toggle"),
            B("🧪 Test Login", callback_data="gmailotp:test"),
        ])
        rows.append([B("🗑 Remove Gmail", callback_data="gmailotp:del")])
    rows.append([B("◀️ Main Menu", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit=edit)


async def handle_gmail_otp_text(update, context, text: str):
    try:
        await update.message.delete()
    except BadRequest:
        pass
    lines = [x.strip() for x in text.strip().splitlines() if x.strip()]
    addr, pwd = "", ""
    if len(lines) >= 2:
        addr, pwd = lines[0], lines[1]
    elif "|" in text:
        parts = [x.strip() for x in text.split("|", 1)]
        addr, pwd = parts[0], parts[1]
    else:
        parts = text.strip().split(None, 1)
        if len(parts) == 2:
            addr, pwd = parts[0], parts[1]
    addr = re.sub(r"^(gmail|email)\s*[:：]\s*", "", addr, flags=re.I).strip()
    pwd = re.sub(r"^(app\s*password|password|pass)\s*[:：]\s*", "", pwd, flags=re.I).strip()
    if not EMAIL_RE.match(addr) or len(re.sub(r"\s+", "", pwd)) < 8:
        await reply(
            update,
            "❌ Please send a valid Gmail address and 16-character App Password on 2 lines.\n\n" + GMAIL_OTP_SET_PROMPT,
            M([[B("◀️ Back", callback_data="gmailotp:menu")]]),
            kind="prompt",
        )
        return
    await reply(update, "🧪 Testing Gmail IMAP connection…", kind="temp")
    ok, msg = await imap_otp.test_connection(addr, pwd)
    if not ok:
        await reply(
            update,
            f"❌ {esc(msg)}\n\nMake sure 2-Step Verification is on and you used a Google <b>App Password</b> (not your normal Gmail password).",
            M([[B("🔄 Try Again", callback_data="gmailotp:set")], [B("◀️ Back", callback_data="gmailotp:menu")]]),
        )
        return
    context.user_data["await"] = None
    store.set("gmail_address", addr)
    store.set("gmail_app_password", re.sub(r"\s+", "", pwd))
    store.set("gmail_auto_otp", True)
    await reply(update, f"✅ {esc(msg)} Auto Gmail OTP is now ON.", kind="temp")
    await show_gmail_otp_menu(update, context, edit=False)


# ---------------------------------------------------------------- backup emails menu

EMAIL_ADD_PROMPT = (
    "📧 <b>Add Backup Emails</b>\n"
    "Send a <b>.txt / .csv file</b> containing emails, OR paste them directly as text (one per line).\n\n"
    "• Duplicate emails are skipped automatically.\n"
    "• Used emails are never reused."
)

EMAIL_REM_PROMPT = (
    "🗑 <b>Remove Backup Emails</b>\n"
    "Send a <b>.txt / .csv file</b> or paste the email(s) you want to remove."
)


async def maybe_alert_low_emails(bot, chat_id: int, remaining: int):
    """Automatically alert the user when 3 unused emails remain (or 0 left)."""
    kb = M([[B("➕ Add Emails", callback_data="email:add")], [B("📧 Backup Emails", callback_data="email:menu")]])
    if remaining == 3:
        await bot.send_message(
            chat_id,
            "⚠️ <b>ইমেইল অ্যালার্ট!</b>\n"
            "আপনার ব্যাকআপ লিস্টে আর মাত্র <b>৩টি</b> ইমেইল বাকি আছে। অনুগ্রহ করে নতুন ইমেইল যুক্ত করুন।",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
    elif remaining == 0:
        await bot.send_message(
            chat_id,
            "🚨 <b>ব্যাকআপ ইমেইল শেষ!</b>\n"
            "আপনার ব্যাকআপ লিস্টের সব ইমেইল ব্যবহার হয়ে গেছে। নতুন ইমেইল যুক্ত করুন।",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )


def _fill_auto_saved_data(su_data: dict, s_now: dict):
    su_data.update(s_now.get("last_profile") or {})
    if s_now.get("verify_method", "id_photo") == "card":
        su_data.update(store.get_available_card(data=s_now) or {})
    else:
        avail_id = store.get_available_id_photo(data=s_now)
        if avail_id:
            fp = store.id_photo_path(avail_id, data=s_now)
            if fp:
                su_data["id_photo"] = fp
                su_data["id_photo_id"] = avail_id["id"]
    last_ref = (s_now.get("last_referral") or "").strip()
    if last_ref:
        su_data["referral_code"] = last_ref
    pf.derive(su_data)


async def show_emails_menu(update, context, edit=True):
    st = store.email_stats()
    job = context.application.bot_data.get("job")
    cur_email = None
    if job and not job["task"].done():
        cur_email = job.get("email")
    upcoming = store.upcoming_emails(limit=3, current_email=cur_email)
    lines = [
        "📧 <b>Backup Emails</b>",
        f"Ready (unused): <b>{st['unused']}</b> | Used: <b>{st['used']}</b> (✅ {st['completed']} completed, ❌ {st['incomplete']} incomplete)",
        "",
    ]
    if upcoming:
        lines.append("<b>Queue (showing next 3):</b>")
        for idx, (em, badge) in enumerate(upcoming, 1):
            lines.append(f"{idx}. <code>{esc(em)}</code> — {badge}")
    else:
        lines.append("<i>No unused emails in queue. Tap <b>Add Emails</b> to upload a file or paste emails.</i>")
    rows = [
        [B("➕ Add Emails", callback_data="email:add"), B("🗑 Remove Emails", callback_data="email:rem")],
    ]
    if st["total"] > 0:
        rows.append([B("📄 Download Emails File", callback_data="email:download")])
    rows.append([B("◀️ Main Menu", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit=edit)


async def send_emails_file(update, context):
    content = store.format_emails_export()
    if not content.strip():
        await reply(update, "📧 No backup emails saved yet.", kind="temp")
        return
    bio = io.BytesIO(content.encode("utf-8"))
    bio.name = "backup_emails.txt"
    st = store.email_stats()
    await update.get_bot().send_document(
        update.effective_chat.id,
        document=bio,
        filename="backup_emails.txt",
        caption=f"📧 Backup Emails ({st['unused']} unused, {st['completed']} completed, {st['incomplete']} incomplete)",
    )


async def _handle_emails_input(update, context, raw_text: str, mode: str):
    emails = store.extract_emails(raw_text)
    if not emails:
        prompt = EMAIL_ADD_PROMPT if mode == "add" else EMAIL_REM_PROMPT
        await reply(
            update,
            "❌ No valid email addresses found.\n\n" + prompt,
            M([[B("◀️ Back to Backup Emails", callback_data="email:menu")]]),
            kind="prompt",
        )
        return
    context.user_data["await"] = None
    if mode == "add":
        added, unused = store.add_emails(emails)
        skipped = len(emails) - added
        msg = f"✅ Added <b>{added}</b> email(s) to backup pool (<b>{unused}</b> ready)."
        if skipped:
            msg += f" <i>({skipped} duplicate skipped)</i>"
    else:
        removed, unused = store.remove_emails(emails)
        msg = f"🗑 Removed <b>{removed}</b> email(s) from backup pool (<b>{unused}</b> ready)."
    await reply(update, msg, kind="temp")
    await show_emails_menu(update, context, edit=False)


# ---------------------------------------------------------------- sign up flow

async def start_signup_flow(update, context, url: str | None = None):
    job = context.application.bot_data.get("job")
    if job and not job["task"].done():
        await reply(update, "⏳ A sign up is already running. Please wait for it to finish, or /cancel", kind="temp")
        return
    s = store.load()
    if not s["gemini_api_key"] or not s["main_model"]:
        await reply(update, "⚠️ Please set your Gemini API key and main model first.",
                    M([[B("🔑 API Key", callback_data="key:menu"), B("🤖 Models", callback_data="model:menu")]]))
        return
    context.user_data["su"] = {"url": None, "email": None, "notes": [], "data": {}, "hint": None}
    if url:
        store.set("last_url", url)
        context.user_data["su"]["url"] = url
        next_em, rem = store.pop_next_email()
        if next_em:
            context.user_data["su"]["email"] = next_em
            context.user_data["su"]["from_pool"] = True
            await maybe_alert_low_emails(update.get_bot(), update.effective_chat.id, rem)
            if s.get("auto_saved_details"):
                _fill_auto_saved_data(context.user_data["su"]["data"], s)
                await launch_job(update, context)
            else:
                await reply(update, f"📧 Using backup email: <code>{esc(next_em)}</code>", kind="temp")
                await ask_profile(update, context)
        else:
            context.user_data["await"] = "su_email"
            await reply(update, f"🔗 Site: {esc(url)}\n\n📧 Send the email address to sign up with.", kind="prompt")
    elif s.get("auto_saved_details") and (s.get("last_url") or "").strip():
        last_url = s["last_url"].strip()
        context.user_data["su"]["url"] = last_url
        next_em, rem = store.pop_next_email()
        if next_em:
            context.user_data["su"]["email"] = next_em
            context.user_data["su"]["from_pool"] = True
            await maybe_alert_low_emails(update.get_bot(), update.effective_chat.id, rem)
            _fill_auto_saved_data(context.user_data["su"]["data"], s)
            await launch_job(update, context)
        else:
            context.user_data["await"] = "su_email"
            await reply(
                update,
                f"⚡ <b>Auto Saved Details is On</b>\n🔗 Site: {esc(last_url)}\n\n"
                + f"📧 No unused backup emails left. Send an email address to start immediately (saved name, DOB, "
                + f"{'ID photo' if s.get('verify_method', 'id_photo') == 'id_photo' else 'virtual card'} "
                + "&amp; referral will be used automatically).",
                M([[B("🔗 Change Site Link", callback_data="su:change_url")], [B("➕ Add Backup Emails", callback_data="email:add")]]),
                kind="prompt",
            )
    else:
        context.user_data["await"] = "su_url"
        await reply(update, "🔗 Send the link of the site to sign up on.\n"
                            "<i>The sign up page link works best.</i>", kind="prompt")


def normalize_url(text: str) -> str | None:
    text = text.strip()
    if " " in text or "." not in text:
        return None
    if not re.match(r"^https?://", text, re.I):
        text = "https://" + text
    return text


# ---------------------------------------------------------------- age verification mode menu

async def show_verify_menu(update, context, edit=True):
    s = store.load()
    vm = s.get("verify_method", "id_photo")
    if vm not in ("id_photo", "card"):
        vm = "id_photo"
    photos = store.list_id_photos(s)
    p_ready = sum(1 for x in photos if store.id_photo_cooldown_remaining(x, s) == 0)
    cards = store.list_cards(s)
    c_ready = sum(1 for c in cards if store.card_cooldown_remaining(c, s) == 0)
    lines = [
        "🛡 <b>Age Verification Method</b>",
        f"Active method: <b>{'🪪 ID Photo' if vm == 'id_photo' else '💳 Virtual Card'}</b>",
        "",
        f"🪪 <b>ID Photos:</b> {p_ready}/{len(photos)} ready (5-day fail cooldown, max 3 tries)",
        f"💳 <b>Virtual Cards:</b> {c_ready}/{len(cards)} ready (10-day fail cooldown, max 3 tries)",
        "",
        "<i>Choose which method the bot uses on every sign up (works with Auto Saved Details and separate saved recipes for each mode).</i>",
    ]
    rows = [
        [
            B("✅ Active: 🪪 ID Photo" if vm == "id_photo" else "🪪 Use ID Photo", callback_data="verify:set:id_photo"),
            B("📂 Manage ID Photos", callback_data="idphoto:menu"),
        ],
        [
            B("✅ Active: 💳 Virtual Card" if vm == "card" else "💳 Use Virtual Card", callback_data="verify:set:card"),
            B("📂 Manage Cards", callback_data="card:menu"),
        ],
        [B("◀️ Main Menu", callback_data="menu")],
    ]
    await reply(update, "\n".join(lines), M(rows), edit=edit)


# ---------------------------------------------------------------- backup cards menu

CARDS_ADD_PROMPT = (
    "💳 <b>Add Backup Card(s)</b>\n"
    "Send <b>one or multiple cards</b> at once in either format:\n\n"
    "<b>Compact (one per line — best for multiple):</b>\n"
    "<code>4111111111111111|08/28|123|10001\n"
    "5200000000000002|11/27|456|90001</code>\n\n"
    "<b>Or labeled (separate multiple cards with a blank line):</b>\n"
    "<code>Card number: 4111111111111111\n"
    "Expiry: 08/28\n"
    "CVV: 123\n"
    "ZIP code: 10001</code>\n\n"
    "• Failed cards stay saved on a <b>10-day cooldown</b> and the bot auto-switches to the next ready card.\n"
    "• Your message is deleted immediately after it is read."
)


def parse_cards_bulk(text: str) -> list[dict]:
    """Parse one or multiple cards from compact (num|MM/YY|cvv|zip) or labeled blocks."""
    out: list[dict] = []
    labeled_lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            labeled_lines.append("")
            continue
        if "|" in line and ":" not in line:
            parts = [x.strip() for x in line.split("|")]
            if len(parts) >= 3:
                num = re.sub(r"\D", "", parts[0])
                exp = parts[1]
                cvv = re.sub(r"\D", "", parts[2])
                zip_c = parts[3].strip() if len(parts) >= 4 else ""
                if len(num) >= 12 and pf.parse_card_expiry(exp):
                    c = {"card_number": num, "card_expiry": exp, "card_cvv": cvv}
                    if zip_c:
                        c["zip_code"] = zip_c
                    out.append(c)
                    continue
        labeled_lines.append(raw_line)
    blocks: list[list[str]] = []
    cur: list[str] = []
    for line in labeled_lines:
        s = line.strip()
        if not s:
            if cur:
                blocks.append(cur)
                cur = []
            continue
        if cur and re.match(r"^(card\s*number|card|cc|number)\s*[:：]", s, re.I):
            blocks.append(cur)
            cur = [line]
        else:
            cur.append(line)
    if cur:
        blocks.append(cur)
    for blk in blocks:
        fields, _ = parse_fields("\n".join(blk))
        cf = {k: v for k, v in fields.items() if k in CARD_FIELDS}
        if not cf.get("card_expiry") and cf.get("card_exp_month") and cf.get("card_exp_year"):
            cf["card_expiry"] = f"{cf['card_exp_month']}/{cf['card_exp_year']}"
        num = re.sub(r"\D", "", str(cf.get("card_number") or ""))
        if len(num) >= 12:
            if cf.get("card_expiry") and not pf.parse_card_expiry(cf["card_expiry"]):
                continue
            cf["card_number"] = num
            out.append({k: v for k, v in cf.items() if k in ("card_number", "card_expiry", "card_cvv", "zip_code")})
    return out


async def show_cards_menu(update, context, edit=True):
    s = store.load()
    cards = store.list_cards(s)
    now = time.time()
    active_k = store.card_key(s.get("last_card") or {})
    ready_cnt = sum(1 for c in cards if store.card_cooldown_remaining(c, s, now) == 0)
    cd_cnt = len(cards) - ready_cnt
    lines = [
        "💳 <b>Backup Cards</b>",
        f"Saved: <b>{len(cards)}</b> ({ready_cnt} ready, {cd_cnt} on 10-day cooldown)",
        "<i>If a card fails on Confirm, it stays saved on a 10-day cooldown and the bot switches to the next ready card automatically.</i>",
    ]
    rows = []
    if cards:
        lines.append("")
        for i, c in enumerate(cards):
            ck = store.card_key(c)
            rem = store.card_cooldown_remaining(ck, s, now)
            bits = [pf.mask_card(c.get("card_number", ""))]
            if c.get("card_expiry"):
                bits.append(c["card_expiry"])
            if c.get("zip_code"):
                bits.append(f"ZIP {c['zip_code']}")
            info = " · ".join(bits)
            if rem > 0:
                status = f"⏳ {fmt_cooldown(rem)}"
                row = [
                    B(f"🔓 Reset #{i + 1}", callback_data=f"card:clearcd:{i}"),
                    B(f"🗑 Delete #{i + 1}", callback_data=f"card:del:{i}"),
                ]
            elif ck == active_k:
                status = "✅ Active"
                row = [B(f"🗑 Delete #{i + 1}", callback_data=f"card:del:{i}")]
            else:
                status = "🟢 Ready"
                row = [
                    B(f"✅ Use #{i + 1}", callback_data=f"card:use:{i}"),
                    B(f"🗑 Delete #{i + 1}", callback_data=f"card:del:{i}"),
                ]
            lines.append(f"{i + 1}. <code>{esc(info)}</code> — {status}")
            rows.append(row)
    else:
        lines.append("\nNo cards saved yet. Tap <b>Add Card(s)</b> to add your primary and backup cards.")
    if cd_cnt > 0:
        rows.append([B(f"🔓 Reset All Cooldowns ({cd_cnt})", callback_data="card:clearall")])
    rows.append([B("➕ Add Card(s)", callback_data="card:add")])
    if verify_method_active() != "card":
        rows.append([B("✅ Use Virtual Card for Sign Ups", callback_data="verify:set:card")])
    rows.append([B("◀️ Verify Menu", callback_data="verify:menu"), B("🏠 Main Menu", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit=edit)


async def handle_cards_add_text(update, context, text):
    try:
        await update.message.delete()
    except BadRequest:
        pass
    cards = parse_cards_bulk(text)
    if not cards:
        await reply(
            update,
            "❌ No valid cards recognized. Use <code>4111111111111111|08/28|123|10001</code> (one per line) "
            "or labeled <code>Card number / Expiry / CVV / ZIP code</code>.",
            M([[B("◀️ Back to Cards", callback_data="card:menu")]]),
            kind="prompt",
        )
        return
    added, updated = 0, 0
    for c in cards:
        is_new, _ = store.add_card(c)
        if is_new:
            added += 1
        else:
            updated += 1
    context.user_data["await"] = None
    msg_parts = []
    if added:
        msg_parts.append(f"{added} added")
    if updated:
        msg_parts.append(f"{updated} updated")
    await reply(update, f"✅ Cards saved ({', '.join(msg_parts)}).", kind="temp")
    await show_cards_menu(update, context, edit=False)


# ---------------------------------------------------------------- backup ID photos menu

IDPHOTO_ADD_PROMPT = (
    "🪪 <b>Add Backup ID Photo(s)</b>\n"
    "Send <b>one or multiple ID photos</b> here (as photos or image files).\n\n"
    "• Each photo is saved to your backup pool and uploaded into <b>both</b> slots automatically.\n"
    "• If a photo fails age confirmation, it goes on a <b>5-day cooldown</b> and the bot retries with the next ready photo (up to 3 tries).\n"
    "• When you finish sending photos, tap <b>Done</b> below."
)


async def show_idphoto_menu(update, context, edit=True):
    s = store.load()
    photos = store.list_id_photos(s)
    now = time.time()
    active_id = str(s.get("active_id_photo") or "")
    ready_cnt = sum(1 for x in photos if store.id_photo_cooldown_remaining(x, s, now) == 0)
    cd_cnt = len(photos) - ready_cnt
    lines = [
        "🪪 <b>Backup ID Photos</b>",
        f"Saved: <b>{len(photos)}</b> ({ready_cnt} ready, {cd_cnt} on 5-day cooldown)",
        "<i>Failed photos stay saved on a 5-day cooldown (auto-resets on day 6, or reset manually anytime). Up to 3 tries per sign up.</i>",
    ]
    rows = []
    if photos:
        lines.append("")
        for i, item in enumerate(photos):
            pid = item["id"]
            rem = store.id_photo_cooldown_remaining(pid, s, now)
            added = item.get("added_at") or ""
            label = f"ID Photo #{i + 1}" + (f" ({added})" if added else "")
            if rem > 0:
                status = f"⏳ Cooldown ({fmt_cooldown(rem)})"
                row = [
                    B(f"👁 #{i + 1}", callback_data=f"idphoto:view:{i}"),
                    B(f"🔓 Reset #{i + 1}", callback_data=f"idphoto:clearcd:{i}"),
                    B(f"🗑 Del #{i + 1}", callback_data=f"idphoto:del:{i}"),
                ]
            elif pid == active_id:
                status = "✅ Active"
                row = [
                    B(f"👁 #{i + 1}", callback_data=f"idphoto:view:{i}"),
                    B(f"🗑 Del #{i + 1}", callback_data=f"idphoto:del:{i}"),
                ]
            else:
                status = "🟢 Ready (backup)"
                row = [
                    B(f"✅ Use #{i + 1}", callback_data=f"idphoto:use:{i}"),
                    B(f"👁 #{i + 1}", callback_data=f"idphoto:view:{i}"),
                    B(f"🗑 Del #{i + 1}", callback_data=f"idphoto:del:{i}"),
                ]
            lines.append(f"{i + 1}. <b>{esc(label)}</b> — {status}")
            rows.append(row)
    else:
        lines.append("\nNo ID photos saved yet. Tap <b>Add ID Photo(s)</b> to add your primary and backup photos.")
    if cd_cnt > 0:
        rows.append([B(f"🔓 Reset All Cooldowns ({cd_cnt})", callback_data="idphoto:clearall")])
    rows.append([B("➕ Add ID Photo(s)", callback_data="idphoto:add")])
    if verify_method_active() != "id_photo":
        rows.append([B("✅ Use ID Photo for Sign Ups", callback_data="verify:set:id_photo")])
    rows.append([B("◀️ Verify Menu", callback_data="verify:menu"), B("🏠 Main Menu", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit=edit)


async def show_ready(update, context):
    su = context.user_data["su"]
    d = su["data"]
    name = d.get("name") or " ".join(x for x in (d.get("first_name"), d.get("last_name")) if x)
    vm = verify_method_active()
    if vm == "card":
        verify_line = "💳 Card: Ask when needed"
        if d.get("card_number"):
            bits = [pf.mask_card(d["card_number"])]
            if d.get("card_expiry"):
                bits.append(d["card_expiry"])
            if d.get("zip_code"):
                bits.append(f"ZIP {d['zip_code']}")
            backups = sum(
                1 for c in store.list_cards()
                if store.card_key(c) != store.card_key(d["card_number"]) and store.card_cooldown_remaining(c) == 0
            )
            card_txt = ", ".join(bits) + (f" (+{backups} backup{'s' if backups != 1 else ''})" if backups else "")
            verify_line = f"💳 Card: {esc(card_txt)}"
    else:
        id_txt = "Skip / Ask when needed"
        if d.get("id_photo"):
            cur_pid = d.get("id_photo_id") or ""
            backups = sum(
                1 for x in store.list_id_photos()
                if x["id"] != cur_pid and store.id_photo_cooldown_remaining(x) == 0
            )
            id_txt = "Ready ✅" + (f" (+{backups} backup{'s' if backups != 1 else ''})" if backups else "")
        verify_line = f"🪪 ID Photo: {esc(id_txt)}"
    text = ("🧾 <b>Ready to Start</b>\n"
            f"🔗 {esc(su['url'])}\n📧 {esc(su['email'])}\n"
            f"👤 Name: {esc(name) or 'Ask when needed'}\n"
            f"🎂 Date of birth: {esc(d.get('dob')) or 'Ask when needed'}\n"
            f"🔐 Password: {'Provided' if d.get('password') else 'Ask when needed'}\n"
            f"🛡 Mode: {'🪪 ID Photo' if vm == 'id_photo' else '💳 Virtual Card'}\n"
            f"{verify_line}\n"
            f"🎁 Referral code: {esc(d.get('referral_code')) or 'Skip (none)'}\n"
            f"📝 Instructions: {esc(' / '.join(su['notes'])) or 'None'}\n"
            f"🖼 Reference screenshot: {'Attached' if su['hint'] else 'None'}\n\n"
            "Optionally send extra instructions or a reference screenshot now, then tap Start.")
    await reply(update, text, M([[B("▶️ Start", callback_data="su:start")],
                                 [B("❌ Cancel", callback_data="su:cancel")]]))


def parse_fields(text: str) -> tuple[dict, list]:
    """Split 'Key: value' lines into profile fields; everything else is a free-text note."""
    fields, notes = {}, []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^([^:：]{1,25})\s*[:：]\s*(.+)$", line)
        key = pf.norm_key(m.group(1)) if m else None
        if key in PROFILE_FIELDS:
            fields[key] = m.group(2).strip()
        else:
            notes.append(line)
    return fields, notes


def parse_notes(su: dict, text: str):
    fields, notes = parse_fields(text)
    su["data"].update(fields)
    su["notes"] += notes


async def ask_profile(update, context):
    context.user_data["await"] = "su_profile"
    last = store.get("last_profile") or {}
    rows = []
    if last.get("first_name") or last.get("dob"):
        summary = " ".join(x for x in (last.get("first_name"), last.get("last_name")) if x)
        if last.get("dob"):
            summary += f", {last['dob']}"
        rows.append([B(f"♻️ Use last details ({summary[:40]})", callback_data="su:profile_last")])
    rows.append([B("⏭ Skip", callback_data="su:profile_skip")])
    await reply(update, PROFILE_PROMPT, M(rows), kind="prompt")


async def handle_profile_text(update, context, text):
    su = context.user_data["su"]
    fields, notes = parse_fields(text)
    try:
        await update.message.delete()
    except BadRequest:
        pass
    if not fields:
        await reply(update, "❌ No details were recognized. Please use this format:\n\n"
                            "<code>First name: John\nLast name: Smith\nDate of birth: 15/08/1998</code>",
                    M([[B("⏭ Skip", callback_data="su:profile_skip")]]), kind="prompt")
        return
    if "dob" in fields and not pf.parse_dob(fields["dob"]):
        await reply(update, "❌ The date of birth was not recognized.\n"
                            "Please send the details again using <b>DD/MM/YYYY</b>, for example "
                            "<code>Date of birth: 15/08/1998</code>",
                    M([[B("⏭ Skip", callback_data="su:profile_skip")]]), kind="prompt")
        return
    if "dob" in fields:
        d, mth, y = pf.parse_dob(fields["dob"])
        fields["dob"] = f"{d:02d}/{mth:02d}/{y}"
    su["data"].update(fields)
    su["notes"] += notes
    store.set("last_profile", {k: v for k, v in su["data"].items() if k in ("first_name", "last_name", "name", "dob")})
    if any(k in su["data"] for k in CARD_FIELDS):
        pf.derive(su["data"])
        c_obj = {k: v for k, v in su["data"].items()
                 if k in ("card_number", "card_expiry", "card_cvv", "zip_code")}
        store.set("last_card", c_obj)
        store.add_card(c_obj)
    if su["data"].get("referral_code"):
        store.set("last_referral", su["data"]["referral_code"])
    if verify_method_active() == "card":
        if any(k in su["data"] for k in CARD_FIELDS):
            if su["data"].get("referral_code"):
                context.user_data["await"] = "su_notes"
                await show_ready(update, context)
            else:
                await ask_referral(update, context)
        else:
            await ask_card(update, context)
    else:
        await ask_idphoto(update, context)


async def ask_idphoto(update, context):
    context.user_data["await"] = "su_idphoto"
    avail = store.get_available_id_photo()
    rows = []
    if avail:
        ready_cnt = sum(1 for x in store.list_id_photos() if store.id_photo_cooldown_remaining(x) == 0)
        rows.append([B(f"♻️ Use ready ID photo ({ready_cnt} ready)", callback_data="su:idphoto_last")])
    rows.append([B("⏭ Skip", callback_data="su:idphoto_skip")])
    await reply(update, ID_PHOTO_PROMPT, M(rows), kind="prompt")


async def ask_card(update, context):
    context.user_data["await"] = "su_card"
    avail = store.get_available_card() or {}
    rows = []
    if avail.get("card_number"):
        parts = [pf.mask_card(avail["card_number"])]
        if avail.get("card_expiry"):
            parts.append(avail["card_expiry"])
        if avail.get("zip_code"):
            parts.append(f"ZIP {avail['zip_code']}")
        summary = ", ".join(parts)
        rows.append([B(f"♻️ Use ready card ({summary[:38]})", callback_data="su:card_last")])
    rows.append([B("⏭ Skip", callback_data="su:card_skip")])
    await reply(update, CARD_PROMPT, M(rows), kind="prompt")


async def handle_card_text(update, context, text):
    su = context.user_data["su"]
    fields, notes = parse_fields(text)
    try:
        await update.message.delete()
    except BadRequest:
        pass
    card_fields = {k: v for k, v in fields.items() if k in CARD_FIELDS}
    if not card_fields:
        await reply(update, "❌ No card details were recognized. Please use this format:\n\n"
                            "<code>Card number: 4111111111111111\nExpiry: 08/28\nCVV: 123\nZIP code: 10001</code>",
                    M([[B("⏭ Skip", callback_data="su:card_skip")]]), kind="prompt")
        return
    if not card_fields.get("card_expiry") and card_fields.get("card_exp_month") and card_fields.get("card_exp_year"):
        card_fields["card_expiry"] = f"{card_fields['card_exp_month']}/{card_fields['card_exp_year']}"
    if "card_expiry" in card_fields and not pf.parse_card_expiry(card_fields["card_expiry"]):
        await reply(update, "❌ The expiry date was not recognized.\n"
                            "Please send the details again using <b>MM/YY</b>, for example <code>Expiry: 08/28</code>",
                    M([[B("⏭ Skip", callback_data="su:card_skip")]]), kind="prompt")
        return
    su["data"].update(card_fields)
    pf.derive(su["data"])
    su["notes"] += notes
    c_obj = {k: v for k, v in su["data"].items()
             if k in ("card_number", "card_expiry", "card_cvv", "zip_code")}
    store.set("last_card", c_obj)
    store.add_card(c_obj)
    await ask_referral(update, context)


async def ask_referral(update, context):
    context.user_data["await"] = "su_referral"
    last_ref = (store.get("last_referral") or "").strip()
    rows = []
    if last_ref:
        rows.append([B(f"♻️ Use last code ({last_ref[:30]})", callback_data="su:ref_last")])
    rows.append([B("⏭ Skip", callback_data="su:ref_skip")])
    await reply(update, REFERRAL_PROMPT, M(rows), kind="prompt")


async def handle_referral_text(update, context, text):
    su = context.user_data["su"]
    fields, notes = parse_fields(text)
    code = (fields.get("referral_code") or text.strip()).strip()
    if not code:
        await reply(update, "❌ Please send a valid referral code, or tap Skip.",
                    M([[B("⏭ Skip", callback_data="su:ref_skip")]]), kind="prompt")
        return
    su["data"]["referral_code"] = code
    store.set("last_referral", code)
    context.user_data["await"] = "su_notes"
    await show_ready(update, context)


async def launch_job(update, context):
    su = context.user_data.pop("su", None)
    context.user_data["await"] = None
    if not su or not su.get("url") or not su.get("email"):
        await reply(update, "Some details are missing. Please start again from 🚀 New Sign Up.", kb_main())
        return
    app = context.application
    chat_id = update.effective_chat.id
    job = {"future": None, "secret": False, "log": [], "msg": None, "chat_id": chat_id, "email": su["email"]}
    job["task"] = app.create_task(run_job(app, job, su))
    app.bot_data["job"] = job


async def run_job(app: Application, job: dict, su: dict):
    bot = app.bot
    chat_id = job["chat_id"]
    domain = domain_of(su["url"])
    await clear_screen(bot, chat_id)
    job["msg"] = await bot.send_message(
        chat_id, f"🚀 Starting sign up on {esc(domain)}…\n📧 <code>{esc(su['email'])}</code>",
        parse_mode=ParseMode.HTML, reply_markup=kb_job()
    )

    async def progress(text: str):
        job["log"] = (job["log"] + [text])[-8:]
        body = f"🚀 <b>{esc(domain)}</b>\n\n" + "\n".join(esc(x) for x in job["log"])
        try:
            await job["msg"].edit_text(body, parse_mode=ParseMode.HTML, reply_markup=kb_job())
        except BadRequest:
            pass
        except Exception:  # noqa: BLE001 - progress is best effort
            log.exception("progress edit failed")

    job_started_at = time.time()

    async def ask(question: str, secret: bool) -> str:
        q_str = str(question or "").strip()
        q_low = q_str.lower()
        is_code_ask = any(w in q_low for w in ("code", "otp", "verification"))
        if is_code_ask:
            s_otp = store.load()
            g_addr = (s_otp.get("gmail_address") or "").strip()
            g_pwd = (s_otp.get("gmail_app_password") or "").strip()
            if g_addr and g_pwd and s_otp.get("gmail_auto_otp", True):
                await progress(f"📬 Checking Gmail for code sent to {su['email']} (up to 45s)…")
                auto_code = await imap_otp.fetch_otp_code(
                    g_addr, g_pwd, su["email"], since_ts=job_started_at, timeout_seconds=45
                )
                if auto_code:
                    await progress(f"✅ Auto-fetched code from Gmail ({auto_code}) — continuing…")
                    return auto_code
                await progress("⚠️ Code not found in Gmail within 45s — asking in Telegram.")

        fut = asyncio.get_running_loop().create_future()
        job["future"], job["secret"] = fut, secret
        note = "\n<i>Your reply will be deleted after it is received.</i>" if secret else ""
        if is_code_ask and su["email"].lower() not in q_low:
            prompt_text = (
                f"❓ Please enter the 6-digit code sent to {esc(su['email'])}\n"
                f"Example: 482913{note}"
            )
        else:
            prompt_text = f"❓ {esc(q_str)}{note}"
        m = await bot.send_message(chat_id, prompt_text, parse_mode=ParseMode.HTML,
                                   reply_markup=kb_job())
        job.setdefault("ask_ids", []).append(m.message_id)
        try:
            return await asyncio.wait_for(fut, ANSWER_TIMEOUT)
        except asyncio.TimeoutError:
            raise RuntimeError("No reply received within 10 minutes") from None
        finally:
            job["future"] = None

    used_proxy_raw = None
    try:
        await progress("🌐 Checking connection")
        try:
            raw, proxy, info, removed = await pick_working_proxy(app.bot_data["pw"], progress)
        except RuntimeError as e:
            await bot.send_message(chat_id, f"❌ {esc(e)}", parse_mode=ParseMode.HTML,
                                   reply_markup=M([[B("🌐 Proxy Menu", callback_data="proxy:menu")]]))
            return
        if removed:
            await notify_removed(bot, [chat_id], removed, "dead or non-US before sign up")
        if proxy:
            num = store.get("proxies").index(raw) + 1
            where = ", ".join(x for x in ((info or {}).get("city"), (info or {}).get("country")) if x)
            await progress(f"🌐 Using proxy {num}: IP {(info or {}).get('ip', '?')}" + (f" ({where})" if where else ""))
            used_proxy_raw = raw
        else:
            await progress("🏠 Using direct connection (no proxy selected)")
        s = store.load()
        async def send_status_photo(photo_bytes: bytes, caption: str):
            try:
                await bot.send_photo(chat_id, photo_bytes, caption=caption[:1024])
            except Exception:  # noqa: BLE001
                pass

        agent = SignupJob(
            app.bot_data["pw"], make_think(progress), ask, progress,
            url=su["url"], email=su["email"], data=su["data"], notes=" / ".join(su["notes"]),
            hint_image=su["hint"], proxy=proxy, headless=HEADLESS,
            use_recipes=s["use_recipes"], max_steps=MAX_STEPS,
            timezone_id=(info or {}).get("timezone") if proxy else None,
            notify_photo=send_status_photo,
            verify_method=s.get("verify_method", "id_photo"),
        )
        result = await agent.run()
        proxy_note = ""
        if used_proxy_raw:
            proxies_now = store.get("proxies") or []
            used_num = (proxies_now.index(used_proxy_raw) + 1) if used_proxy_raw in proxies_now else None
            store.set_proxy_cooldown(used_proxy_raw, PROXY_COOLDOWN_SECONDS)
            next_idx = store.next_available_proxy_index(after_raw=used_proxy_raw)
            cd_label = fmt_cooldown(PROXY_COOLDOWN_SECONDS)
            if next_idx is not None:
                store.set("active_proxy", next_idx)
                proxy_note = (f"\n🔁 Switched to Proxy {next_idx + 1} (Proxy {used_num} on {cd_label} cooldown)."
                              if used_num is not None else f"\n🔁 Switched to Proxy {next_idx + 1}.")
            elif used_num is not None:
                proxy_note = f"\n⏳ Proxy {used_num} is on {cd_label} cooldown (all proxies currently cooling down)."
            used_proxy_raw = None
        email_marked = False
        if su.get("from_pool"):
            store.mark_email_result(su["email"], completed=bool(result.ok))
            email_marked = True
        if result.ok:
            d = agent.data
            store.add_account({
                "site": domain,
                "email": su["email"],
                "first_name": d.get("first_name", ""),
                "last_name": d.get("last_name", ""),
                "name": d.get("name", ""),
                "dob": d.get("dob", ""),
                "created_at": time.strftime("%Y-%m-%d %H:%M"),
            })
        head = "✅ <b>Sign Up Completed</b>" if result.ok else "❌ <b>Sign Up Not Completed</b>"
        caption = (f"{head}\n🔗 {esc(domain)}\n📧 {esc(su['email'])}\n💬 {esc(result.message)}"
                   + proxy_note
                   + ("\n📚 Recipe saved. The next sign up on this site will be faster." if result.recipe_saved else "")
                   + ("\n<i>A saved recipe was used.</i>" if result.used_recipe else ""))
        kb = M([[B("🚀 New Sign Up", callback_data="su:new")], [B("◀️ Main Menu", callback_data="menu")]])
        if result.screenshot:
            await bot.send_photo(chat_id, result.screenshot, caption=caption[:1000],
                                 parse_mode=ParseMode.HTML, reply_markup=kb)
        else:
            await bot.send_message(chat_id, caption, parse_mode=ParseMode.HTML, reply_markup=kb)
    except asyncio.CancelledError:
        await bot.send_message(chat_id, "⛔ Sign up cancelled. The browser has been closed.", reply_markup=kb_main())
        raise
    except Exception as e:  # noqa: BLE001
        log.exception("job failed")
        await bot.send_message(chat_id, f"❌ Error: {esc(str(e)[:300])}", parse_mode=ParseMode.HTML,
                               reply_markup=kb_main())
    finally:
        if su.get("from_pool") and not locals().get("email_marked"):
            store.mark_email_result(su["email"], completed=False)
        # Put the used proxy on 6-hour cooldown even if the sign up failed, errored, or was cancelled.
        if used_proxy_raw:
            store.set_proxy_cooldown(used_proxy_raw, PROXY_COOLDOWN_SECONDS)
            next_idx = store.next_available_proxy_index(after_raw=used_proxy_raw)
            if next_idx is not None:
                store.set("active_proxy", next_idx)
        # the live progress log is no longer needed once the result is posted
        await delete_now(bot, chat_id, job.pop("ask_ids", []))
        if job.get("msg"):
            delete_later(job["msg"], AUTO_DELETE or None)


# ---------------------------------------------------------------- button router

async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    q = update.callback_query
    data = q.data or ""
    await q.answer()
    ud = context.user_data

    if data == "menu":
        ud["await"] = None
        await reply(update, main_text(), kb_main(), edit=True)
    elif data == "auto_details:toggle":
        store.set("auto_saved_details", not store.get("auto_saved_details"))
        await reply(update, main_text(), kb_main(), edit=True)
    elif data == "su:change_url":
        if "su" not in ud:
            ud["su"] = {"url": None, "email": None, "notes": [], "data": {}, "hint": None}
        ud["await"] = "su_url"
        await reply(update, "🔗 Send the new site link to sign up on.", kind="prompt")
    elif data == "status":
        await reply(update, status_text(), kb_back(), edit=True)
    elif data == "help":
        await reply(update, HELP, kb_back(), edit=True)

    elif data == "key:menu":
        await show_key_menu(update, context)
    elif data == "key:set":
        ud["await"] = "key"
        await reply(update, "✏️ Paste and send your Gemini API key.\n"
                            "<i>The message will be deleted after it is saved.</i>", kind="prompt")
    elif data == "key:del":
        store.set("gemini_api_key", "")
        context.application.bot_data.pop("models_cache", None)
        await show_key_menu(update, context)

    elif data == "model:menu":
        await show_model_menu(update, context)
    elif data == "model:list":
        await show_model_list(update, context)
    elif data in ("model:set_main", "model:set_backup"):
        slot = "main" if data.endswith("main") else "backup"
        ud["await"] = f"model_{slot}"
        label = "main" if slot == "main" else "backup"
        await reply(update, f"✏️ Paste and send the {label} model name (as copied from the model list).",
                    kind="prompt")
    elif data == "model:test":
        await test_models(update, context)
    elif data == "model:clear_backup":
        store.set("backup_model", "")
        await show_model_menu(update, context)

    elif data == "verify:menu":
        ud["await"] = None
        await show_verify_menu(update, context, edit=True)
    elif data.startswith("verify:set:"):
        chosen = data.split(":")[2]
        if chosen in ("id_photo", "card"):
            store.set("verify_method", chosen)
        await show_verify_menu(update, context, edit=True)

    elif data == "card:menu":
        ud["await"] = None
        await show_cards_menu(update, context, edit=True)
    elif data == "card:add":
        ud["await"] = "card_add"
        await reply(update, CARDS_ADD_PROMPT, M([[B("◀️ Back to Cards", callback_data="card:menu")]]), kind="prompt")
    elif data.startswith("card:use:"):
        idx = int(data.split(":")[2])
        cards = store.list_cards()
        if 0 <= idx < len(cards):
            store.set("last_card", cards[idx])
        await show_cards_menu(update, context, edit=True)
    elif data.startswith("card:clearcd:"):
        idx = int(data.split(":")[2])
        cards = store.list_cards()
        if 0 <= idx < len(cards):
            store.clear_card_cooldown(cards[idx])
        await show_cards_menu(update, context, edit=True)
    elif data == "card:clearall":
        store.clear_all_card_cooldowns()
        await show_cards_menu(update, context, edit=True)
    elif data.startswith("card:del:"):
        idx = int(data.split(":")[2])
        store.remove_card(idx)
        await show_cards_menu(update, context, edit=True)

    elif data == "idphoto:menu":
        ud["await"] = None
        await show_idphoto_menu(update, context, edit=True)
    elif data == "idphoto:add":
        ud["await"] = "idphoto_add"
        await reply(
            update,
            IDPHOTO_ADD_PROMPT,
            M([[B("✅ Done / Back to ID Photos", callback_data="idphoto:menu")]]),
            kind="prompt",
        )
    elif data.startswith("idphoto:use:"):
        idx = int(data.split(":")[2])
        photos = store.list_id_photos()
        if 0 <= idx < len(photos):
            store.set("active_id_photo", photos[idx]["id"])
        await show_idphoto_menu(update, context, edit=True)
    elif data.startswith("idphoto:view:"):
        idx = int(data.split(":")[2])
        photos = store.list_id_photos()
        if 0 <= idx < len(photos):
            fp = store.id_photo_path(photos[idx])
            if fp:
                with open(fp, "rb") as fh:
                    m = await update.get_bot().send_photo(
                        update.effective_chat.id, fh, caption=f"🪪 Saved ID Photo #{idx + 1}"
                    )
                delete_later(m, INFO_DELETE)
    elif data.startswith("idphoto:clearcd:"):
        idx = int(data.split(":")[2])
        photos = store.list_id_photos()
        if 0 <= idx < len(photos):
            store.clear_id_photo_cooldown(photos[idx])
        await show_idphoto_menu(update, context, edit=True)
    elif data == "idphoto:clearall":
        store.clear_all_id_photo_cooldowns()
        await show_idphoto_menu(update, context, edit=True)
    elif data.startswith("idphoto:del:"):
        idx = int(data.split(":")[2])
        store.remove_id_photo(idx)
        await show_idphoto_menu(update, context, edit=True)

    elif data == "proxy:menu":
        await show_proxy_menu(update, context, edit=True)
    elif data == "proxy:add":
        ud["await"] = "proxy"
        await reply(update, "➕ Send one or more proxies, one per line.\n\n"
                            "Supported formats:\n<code>http://user:pass@1.2.3.4:8080</code>\n"
                            "<code>1.2.3.4:8080:user:pass</code>\n<code>1.2.3.4:8080</code>\n"
                            "<code>socks5://1.2.3.4:1080</code> (without authentication)", kind="prompt")
    elif data == "proxy:testall":
        await test_all_proxies(update, context)
    elif data == "proxy:auto":
        store.set("auto_switch", not store.get("auto_switch"))
        await show_proxy_menu(update, context, edit=True)
    elif data == "proxy:req":
        store.set("require_proxy", not store.get("require_proxy"))
        await show_proxy_menu(update, context, edit=True)
    elif data == "proxy:deldead":
        n = store.remove_proxies(store.get("dead_proxies") or [])
        try:
            await q.edit_message_text(f"🗑 Deleted {n} proxy(s).")
            delete_later(q.message)
        except BadRequest:
            pass
    elif data == "gmailotp:menu":
        ud["await"] = None
        await show_gmail_otp_menu(update, context, edit=True)
    elif data == "gmailotp:set":
        ud["await"] = "gmailotp_set"
        await reply(
            update,
            GMAIL_OTP_SET_PROMPT,
            M([[B("◀️ Back", callback_data="gmailotp:menu")]]),
            kind="prompt",
        )
    elif data == "gmailotp:toggle":
        store.set("gmail_auto_otp", not store.get("gmail_auto_otp"))
        await show_gmail_otp_menu(update, context, edit=True)
    elif data == "gmailotp:test":
        s_otp = store.load()
        await reply(update, "🧪 Testing Gmail IMAP connection…", kind="temp")
        ok, msg = await imap_otp.test_connection(s_otp.get("gmail_address", ""), s_otp.get("gmail_app_password", ""))
        await reply(update, ("✅ " if ok else "❌ ") + esc(msg), kind="info")
    elif data == "gmailotp:del":
        store.set("gmail_address", "")
        store.set("gmail_app_password", "")
        await reply(update, "🗑 Gmail Auto OTP removed.", kind="temp")
        await show_gmail_otp_menu(update, context, edit=True)
    elif data == "email:menu":
        ud["await"] = None
        await show_emails_menu(update, context, edit=True)
    elif data == "email:add":
        ud["await"] = "email_add"
        await reply(
            update,
            EMAIL_ADD_PROMPT,
            M([[B("◀️ Back to Backup Emails", callback_data="email:menu")]]),
            kind="prompt",
        )
    elif data == "email:rem":
        ud["await"] = "email_rem"
        await reply(
            update,
            EMAIL_REM_PROMPT,
            M([[B("◀️ Back to Backup Emails", callback_data="email:menu")]]),
            kind="prompt",
        )
    elif data == "email:download":
        await send_emails_file(update, context)
    elif data == "acc:menu":
        await show_accounts_menu(update, context)
    elif data == "acc:file":
        await send_accounts_file(update, context)
    elif data == "proxy:off":
        store.set("active_proxy", None)
        await show_proxy_menu(update, context, edit=True)
    elif data == "proxy:ip":
        raw = store.active_proxy_string()
        idx = store.get("active_proxy") if raw else None
        await proxy_test(update, context, idx)
    elif data == "proxy:noop":
        return
    elif data.startswith("proxy:page:"):
        page = int(data.split(":")[2])
        await show_proxy_menu(update, context, edit=True, page=page)
    elif data.startswith("proxy:"):
        _, op, n = data.split(":")
        i = int(n)
        s = store.load()
        if i >= len(s["proxies"]):
            await show_proxy_menu(update, context, edit=True)
            return
        if op == "use":
            raw_sel = s["proxies"][i]
            cooldowns = s.get("proxy_cooldowns") or {}
            cooldowns.pop(raw_sel, None)
            s["proxy_cooldowns"] = cooldowns
            s["active_proxy"] = i
            store.save(s)
            await show_proxy_menu(update, context, edit=True)
        elif op == "test":
            await proxy_test(update, context, i)
        elif op == "del":
            store.remove_proxies([s["proxies"][i]])
            await show_proxy_menu(update, context, edit=True)

    elif data == "rec:menu":
        await show_recipe_menu(update, context)
    elif data == "rec:toggle":
        store.set("use_recipes", not store.get("use_recipes"))
        await show_recipe_menu(update, context)
    elif data.startswith("rec:del:"):
        recs = store.list_recipes()
        i = int(data.split(":")[2])
        if i < len(recs):
            store.delete_recipe(recs[i][0])
        await show_recipe_menu(update, context)

    elif data == "guide:menu":
        await show_guide_menu(update, context)
    elif data == "guide:add":
        ud["await"] = "guide"
        await reply(update, "✏️ Send the site on the first line and the steps below it:\n\n" + GUIDE_EXAMPLE,
                    kind="prompt")
    elif data.startswith("guide:"):
        _, op, n = data.split(":")
        guides = store.get("site_guides") or {}
        keys = sorted(guides, key=str.lower)
        i = int(n)
        if i < len(keys):
            if op == "view":
                await reply(update, f"📝 <b>{esc(keys[i])}</b>\n\n{esc(guides[keys[i]])}",
                            M([[B("◀️ Site Guides", callback_data="guide:menu")]]))
                return
            if op == "del":
                guides.pop(keys[i])
                store.set("site_guides", guides)
        await show_guide_menu(update, context)

    elif data == "su:new":
        await start_signup_flow(update, context)
    elif data in ("su:profile_last", "su:profile_skip"):
        if "su" not in ud:
            await reply(update, "This sign up has expired. Please start again.", kb_main())
            return
        if data == "su:profile_last":
            ud["su"]["data"].update(store.get("last_profile") or {})
        if verify_method_active() == "card":
            await ask_card(update, context)
        else:
            await ask_idphoto(update, context)
    elif data in ("su:card_last", "su:card_skip"):
        if "su" not in ud:
            await reply(update, "This sign up has expired. Please start again.", kb_main())
            return
        if data == "su:card_last":
            ud["su"]["data"].update(store.get_available_card() or store.get("last_card") or {})
            pf.derive(ud["su"]["data"])
        await ask_referral(update, context)
    elif data in ("su:idphoto_last", "su:idphoto_skip"):
        if "su" not in ud:
            await reply(update, "This sign up has expired. Please start again.", kb_main())
            return
        if data == "su:idphoto_last":
            avail = store.get_available_id_photo()
            if avail:
                fp = store.id_photo_path(avail)
                if fp:
                    ud["su"]["data"]["id_photo"] = fp
                    ud["su"]["data"]["id_photo_id"] = avail["id"]
        if ud["su"]["data"].get("referral_code"):
            ud["await"] = "su_notes"
            await show_ready(update, context)
        else:
            await ask_referral(update, context)
    elif data in ("su:ref_last", "su:ref_skip"):
        if "su" not in ud:
            await reply(update, "This sign up has expired. Please start again.", kb_main())
            return
        if data == "su:ref_last":
            last_ref = (store.get("last_referral") or "").strip()
            if last_ref:
                ud["su"]["data"]["referral_code"] = last_ref
        ud["await"] = "su_notes"
        await show_ready(update, context)
    elif data == "su:start":
        await launch_job(update, context)
    elif data == "su:cancel":
        ud.pop("su", None)
        ud["await"] = None
        await reply(update, "Cancelled.", kb_main())
    elif data == "job:cancel":
        job = context.application.bot_data.get("job")
        if job and not job["task"].done():
            job["task"].cancel()
        else:
            await reply(update, "No sign up is running.", kb_main())


# ---------------------------------------------------------------- text and photos

async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    text = update.message.text or ""
    ud = context.user_data

    # 1) a running job is waiting for an answer (code, password...)
    job = context.application.bot_data.get("job")
    if job and job.get("future") and not job["future"].done():
        if job.get("secret"):
            try:
                await update.message.delete()
            except BadRequest:
                pass
        job["future"].set_result(text.strip())
        await delete_now(update.get_bot(), update.effective_chat.id, job.pop("ask_ids", []))
        await reply(update, "👍 Received. Continuing…", kind="temp")
        return

    waiting = ud.get("await")
    if waiting and PROMPT_MSGS.get(update.effective_chat.id):
        await delete_now(update.get_bot(), update.effective_chat.id,
                         [PROMPT_MSGS.pop(update.effective_chat.id)])
    if waiting == "key":
        await handle_key_text(update, context, text)
    elif waiting in ("model_main", "model_backup"):
        await handle_model_text(update, context, text, waiting.split("_")[1])
    elif waiting == "gmailotp_set":
        await handle_gmail_otp_text(update, context, text)
    elif waiting == "email_add":
        await _handle_emails_input(update, context, text, mode="add")
    elif waiting == "email_rem":
        await _handle_emails_input(update, context, text, mode="rem")
    elif waiting == "card_add":
        await handle_cards_add_text(update, context, text)
    elif waiting == "proxy":
        await handle_proxy_text(update, context, text)
    elif waiting == "guide":
        await handle_guide_text(update, context, text)
    elif waiting == "su_url":
        url = normalize_url(text)
        if not url:
            await reply(update, "❌ That does not look like a valid link. Please send it again, or /cancel",
                        kind="prompt")
            return
        store.set("last_url", url)
        ud["su"]["url"] = url
        next_em, rem = store.pop_next_email()
        if next_em:
            ud["su"]["email"] = next_em
            ud["su"]["from_pool"] = True
            await maybe_alert_low_emails(update.get_bot(), update.effective_chat.id, rem)
            s_now = store.load()
            if s_now.get("auto_saved_details"):
                _fill_auto_saved_data(ud["su"]["data"], s_now)
                await launch_job(update, context)
            else:
                await reply(update, f"📧 Using backup email: <code>{esc(next_em)}</code>", kind="temp")
                await ask_profile(update, context)
        else:
            ud["await"] = "su_email"
            await reply(update, "📧 Send the email address to sign up with.", kind="prompt")
    elif waiting == "su_email":
        email = text.strip()
        if not EMAIL_RE.match(email):
            await reply(update, "❌ That does not look like a valid email address. Please send it again, or /cancel",
                        kind="prompt")
            return
        ud["su"]["email"] = email
        s_now = store.load()
        if s_now.get("auto_saved_details"):
            d = ud["su"]["data"]
            d.update(s_now.get("last_profile") or {})
            if s_now.get("verify_method", "id_photo") == "card":
                d.update(store.get_available_card(data=s_now) or {})
            else:
                avail_id = store.get_available_id_photo(data=s_now)
                if avail_id:
                    fp = store.id_photo_path(avail_id, data=s_now)
                    if fp:
                        d["id_photo"] = fp
                        d["id_photo_id"] = avail_id["id"]
            last_ref = (s_now.get("last_referral") or "").strip()
            if last_ref:
                d["referral_code"] = last_ref
            pf.derive(d)
            await launch_job(update, context)
        else:
            await ask_profile(update, context)
    elif waiting == "su_profile":
        await handle_profile_text(update, context, text)
    elif waiting == "su_card":
        await handle_card_text(update, context, text)
    elif waiting == "su_idphoto":
        await reply(
            update,
            "📷 Please send the ID card as a <b>photo</b> (or tap Use saved ID photo / Skip).",
            M(([[B("♻️ Use saved ID photo", callback_data="su:idphoto_last")]] if store.has_id_photo() else [])
              + [[B("⏭ Skip", callback_data="su:idphoto_skip")]]),
            kind="prompt",
        )
    elif waiting == "idphoto_add":
        await reply(
            update,
            "📷 Send one or more <b>ID photos</b> (or tap Done below).",
            M([[B("✅ Done / Back to ID Photos", callback_data="idphoto:menu")]]),
            kind="prompt",
        )
    elif waiting == "su_referral":
        await handle_referral_text(update, context, text)
    elif waiting == "su_notes":
        parse_notes(ud["su"], text)
        if any(k in pf.SECRET_KEYS for k in ud["su"]["data"]):
            try:
                await update.message.delete()
            except BadRequest:
                pass
        await show_ready(update, context)
    else:
        url = normalize_url(text) if re.match(r"^(https?://)?[\w-]+(\.[\w-]+)+(/\S*)?$", text.strip()) else None
        if url:
            await start_signup_flow(update, context, url)
        else:
            await reply(update, main_text(), kb_main())


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    if update.message.photo:
        f = await update.message.photo[-1].get_file()
    elif update.message.document:
        f = await update.message.document.get_file()
    else:
        return
    photo_bytes = bytes(await f.download_as_bytearray())
    ud = context.user_data

    # 1) Running job asked for an ID photo
    job = context.application.bot_data.get("job")
    if job and job.get("future") and not job["future"].done():
        path = store.save_id_photo(photo_bytes)
        job["future"].set_result(path)
        await delete_now(update.get_bot(), update.effective_chat.id, job.pop("ask_ids", []))
        await reply(update, "🪪 ID photo saved & received. Continuing…", kind="temp")
        return

    waiting = ud.get("await")
    if waiting and PROMPT_MSGS.get(update.effective_chat.id):
        await delete_now(update.get_bot(), update.effective_chat.id,
                         [PROMPT_MSGS.pop(update.effective_chat.id)])

    # 2) Adding one or more backup ID photos from main menu (stays in add mode until Done)
    if waiting == "idphoto_add":
        entry, total = store.add_id_photo(photo_bytes)
        await reply(
            update,
            f"✅ Saved as <b>ID Photo #{total}</b>. Send another backup photo, or tap Done.",
            M([[B("✅ Done / Back to ID Photos", callback_data="idphoto:menu")]]),
            kind="prompt",
        )
        return

    # 3) Saving ID photo during sign up setup
    if waiting == "su_idphoto" and "su" in ud:
        entry, total = store.add_id_photo(photo_bytes)
        ud["su"]["data"]["id_photo"] = store.id_photo_path(entry)
        ud["su"]["data"]["id_photo_id"] = entry["id"]
        await reply(update, f"✅ Saved as ID Photo #{total} for this & future sign ups.", kind="temp")
        if ud["su"]["data"].get("referral_code"):
            ud["await"] = "su_notes"
            await show_ready(update, context)
        else:
            await ask_referral(update, context)
        return

    # 4) Reference screenshot on Ready screen
    if waiting == "su_notes" and "su" in ud:
        ud["su"]["hint"] = photo_bytes
        if update.message.caption:
            parse_notes(ud["su"], update.message.caption)
        await show_ready(update, context)
        return

    await reply(update, "Use 🪪 ID Photo from the menu to save your ID photo, or attach a screenshot during sign up.", kb_main())


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    doc = update.message.document
    if not doc:
        return
    ud = context.user_data
    waiting = ud.get("await")
    if waiting not in ("email_add", "email_rem"):
        await reply(
            update,
            "📄 To add or remove emails from a file, open <b>📧 Backup Emails</b> first and tap Add or Remove.",
            M([[B("📧 Backup Emails", callback_data="email:menu")], [B("◀️ Main Menu", callback_data="menu")]]),
        )
        return
    if PROMPT_MSGS.get(update.effective_chat.id):
        await delete_now(update.get_bot(), update.effective_chat.id, [PROMPT_MSGS.pop(update.effective_chat.id)])
    f = await doc.get_file()
    raw_bytes = bytes(await f.download_as_bytearray())
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raw_text = raw_bytes.decode("latin-1", errors="ignore")
    await _handle_emails_input(update, context, raw_text, mode="add" if waiting == "email_add" else "rem")


# ---------------------------------------------------------------- startup

async def on_startup(app: Application):
    app.bot_data["pw"] = await async_playwright().start()
    app.create_task(proxy_maintenance(app))
    await app.bot.set_my_commands([
        BotCommand("menu", "Main menu"),
        BotCommand("signup", "New sign up"),
        BotCommand("cancel", "Cancel the current task"),
        BotCommand("models", "Model list"),
        BotCommand("proxy", "Proxy / IP settings"),
        BotCommand("accounts", "Download saved accounts file"),
        BotCommand("status", "Status"),
        BotCommand("myid", "Show my Telegram ID"),
    ])
    for uid in ALLOWED:
        try:
            delete_later(await app.bot.send_message(uid, "🟢 Bot is online. Send /menu to begin."), INFO_DELETE)
        except Exception:  # noqa: BLE001 - user may not have started the bot yet
            pass
    log.info("Bot started. Allowed users: %s", ALLOWED or "none (setup mode)")


async def on_shutdown(app: Application):
    pw = app.bot_data.get("pw")
    if pw:
        await pw.stop()


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error("Unhandled error", exc_info=context.error)


_instance_lock = None


def single_instance() -> bool:
    """Two copies polling the same bot token fight each other; allow only one."""
    global _instance_lock
    _instance_lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        _instance_lock.bind(("127.0.0.1", 47653))
        return True
    except OSError:
        return False


def main():
    if not TOKEN:
        log.error("BOT_TOKEN is missing. Put BOT_TOKEN=... in the .env file.")
        sys.exit(1)
    if not single_instance():
        log.error("The bot is already running (another copy is open). Exiting.")
        sys.exit(0)
    app = (Application.builder().token(TOKEN).concurrent_updates(True)
           .post_init(on_startup).post_shutdown(on_shutdown).build())
    app.add_handler(CommandHandler(["start", "menu"], cmd_start))
    app.add_handler(CommandHandler("myid", cmd_myid))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("signup", cmd_signup))
    app.add_handler(CommandHandler("models", cmd_models))
    app.add_handler(CommandHandler("proxy", cmd_proxy))
    app.add_handler(CommandHandler(["useproxy", "testproxy", "delproxy"], cmd_proxy_number))
    app.add_handler(CommandHandler("accounts", cmd_accounts))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_photo))
    app.add_handler(MessageHandler(filters.Document.ALL & ~filters.Document.IMAGE, on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()