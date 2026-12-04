"""Channel Hub: price milestone cards, flash-crash alert, economic-event alerts, morning digest, US market-open heatmap."""
from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp
from PIL import Image, ImageDraw, ImageFont

import hub_cards
from hub_core import (BD_MONTHS, BD_TZ, HUB, Channel, ChannelLost, GeminiUnavailable, bd_time_str, bn_num, day_label, esc)

log = logging.getLogger("crypto_analyst.hub.market")

HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36 CryptoBarta/1.0",
                "Accept-Language": "bn,en;q=0.8"}
COIN_NAMES = {"BTC": "Bitcoin", "ETH": "Ethereum", "BNB": "BNB", "SOL": "Solana", "DOGE": "Dogecoin", "XRP": "XRP", "ADA": "Cardano",
              "SUI": "Sui", "TRX": "TRON", "LTC": "Litecoin", "AVAX": "Avalanche", "LINK": "Chainlink", "TON": "Toncoin"}
MILESTONE_COOLDOWN_HOURS = 24
CANDLES_ON_CARD = 10

EVENT_CALENDAR_BASE = "https://www.forexfactory.com/calendar"
EVENT_MIN_IMPACT = "high"
EVENT_CURRENCIES = ("USD",)
EVENT_ALERT_LEAD_1 = 60          # minutes before: analysis post + pin
EVENT_ALERT_LEAD_2 = 30          # minutes before: edit the same message + re-pin
EVENT_IMPACT_DELAY = 15          # minutes after: result + market impact, then unpin
EVENT_HORIZON_HOURS = 168
EVENT_CAL_REFRESH_SECONDS = 3600

US_MARKET_OPEN_START = (9, 30)
US_MARKET_OPEN_END = (10, 30)
US_MARKET_PIN_HOURS = 10

# ================================================================= price milestones + flash crash
def coin_base(symbol: str) -> str:
    return symbol.split("/")[0]


def fmt_level(value: float, step: float) -> str:
    """$80,000 for $500 steps; keeps decimals when the step itself is fractional."""
    decimals = 0 if step >= 1 else min(8, max(2, len(f"{step:.8f}".rstrip("0").split(".")[1])))
    return f"${value:,.{decimals}f}"


def crossed_levels(previous: float, price: float, step: float) -> list[tuple[float, bool]]:
    """Every grid level passed between two prices, in the order the price passed them (level, is_up)."""
    if price > previous:
        first, last = math.floor(previous / step) + 1, math.floor(price / step)
        return [(round(n * step, 8), True) for n in range(first, last + 1)]
    if price < previous:
        first, last = math.ceil(previous / step) - 1, math.ceil(price / step)
        return [(round(n * step, 8), False) for n in range(first, last - 1, -1)]
    return []


def milestone_caption(symbol: str, milestone: float, step: float, is_up: bool, link_url: str) -> str:
    return f'{"📈" if is_up else "📉"} {fmt_level(milestone, step)} <a href="{esc(link_url)}">@{coin_base(symbol).lower()}_price</a>'


async def fetch_snapshot(symbol: str) -> dict[str, Any] | None:
    """One price + 24h change + recent candles, taken together so every number in a post is from the same moment."""
    pool = HUB.exchange_pool()
    if pool is None: return None
    try:
        ticker, _ = await pool.call("fetch_ticker", symbol)
        price = float(ticker.get("last") or ticker.get("close") or 0)
        if price <= 0: return None
        pct = ticker.get("percentage")
        candles: list[Any] = []
        try: candles, _ = await pool.call("fetch_ohlcv", symbol, "15m", limit=CANDLES_ON_CARD)
        except Exception as exc: log.warning("Hub candles unavailable for %s: %s", symbol, exc)  # noqa: BLE001
        return {"price": price, "pct": float(pct) if pct is not None else None, "candles": candles}
    except Exception as exc:  # noqa: BLE001
        log.warning("Hub price unavailable for %s: %s", symbol, exc)
        return None


async def spot_price(symbol: str) -> float | None:
    snap = await fetch_snapshot(symbol)
    return snap["price"] if snap else None


async def render_card(symbol: str, number: float, snap: dict[str, Any]) -> bytes | None:
    """The Channel Hub price card (hub_cards: emerald neon, real coin logo, five candles; red when the coin is down)."""
    if HUB.make_card is None or not snap.get("candles"): return None
    try:
        logo = await HUB.fetch_logo(symbol) if HUB.fetch_logo else None
        change = snap["pct"] if snap.get("pct") is not None else 0.0
        card = await asyncio.to_thread(HUB.make_card, symbol, COIN_NAMES.get(coin_base(symbol), coin_base(symbol)), number, change, snap["candles"], logo_bytes=logo)
        return card.getvalue()
    except Exception as exc:  # noqa: BLE001
        log.warning("Hub price card failed for %s: %s", symbol, exc)
        return None


async def render_flash_card(symbol: str, snap: dict[str, Any]) -> bytes | None:
    """Red FLASH CRASH picture; None when it cannot be drawn (the alert then goes out as plain text)."""
    try:
        logo = await HUB.fetch_logo(symbol) if HUB.fetch_logo else None
        card = await asyncio.to_thread(hub_cards.make_flash_card, symbol, COIN_NAMES.get(coin_base(symbol), coin_base(symbol)), snap["price"],
                                       snap["pct"], snap.get("candles") or [], logo)
        return card.getvalue()
    except Exception as exc:  # noqa: BLE001
        log.warning("Hub flash card failed for %s: %s", symbol, exc)
        return None


async def check_flash_drop(ch: Channel, store: Any, row: Any, snap: dict[str, Any]) -> bool:
    """−5% (BTC) / −7% (ETH) style alert, once per coin per Dhaka day."""
    limit, pct = row["flash_limit"], snap.get("pct")
    if limit is None or pct is None or pct > float(limit): return False
    today = datetime.now(BD_TZ).date().isoformat()
    name = f"day:flash:{row['symbol']}:{today}"
    if not await store.claim(name): return False
    footer = await HUB.footer()
    caption = (f"📉 <b>ফ্ল্যাশ-ক্র্যাশ অ্যালার্ট: {esc(coin_base(row['symbol']))}</b>\n\n"
               f"২৪ ঘণ্টায় <b>{pct:.2f}%</b> পড়েছে\nবর্তমান দাম: <b>${snap['price']:,.0f}</b>\n\n"
               "⚠️ তীব্র বিক্রি চলছে, ভলিউম ও সাপোর্ট লেভেল পর্যবেক্ষণে রাখুন।\n" + footer.html())
    try:
        card = await render_flash_card(row["symbol"], snap)
        mid = await ch.send_photo(card, caption, filename=f"{coin_base(row['symbol'])}_flash.png") if card else None
        if not mid: mid = await ch.send_text(caption)
    except ChannelLost: await store.release(name); raise
    if not mid: await store.release(name); return False
    HUB.note_post("flash"); log.info("Hub flash-crash alert: %s %.2f%%", row["symbol"], pct)
    return True


async def check_milestones(ch: Channel, store: Any, row: Any, snap: dict[str, Any]) -> int:
    symbol, step, price = row["symbol"], float(row["step"]), snap["price"]
    bucket = math.floor(price / step) * step
    if row["last_milestone"] is None:                      # first sight of this coin: remember where it is, post nothing
        await save_baseline(store, symbol, bucket, price); return 0
    previous = float(row["last_price"]) if row["last_price"] is not None else float(row["last_milestone"])
    link_url = await store.get("alert_link_url")
    number_mode = await store.get("card_number")
    sent = 0
    for level, is_up in crossed_levels(previous, price, step):
        if await in_cooldown(store, symbol, level): continue
        caption = milestone_caption(symbol, level, step, is_up, link_url)
        card = await render_card(symbol, price if number_mode == "live" else level, snap)
        mid = await ch.send_photo(card, caption, filename=f"{coin_base(symbol)}_milestone.png") if card else None
        if not mid: mid = await ch.send_text(caption)
        if not mid:
            log.warning("Hub milestone not sent, retrying next pass: %s %s", symbol, level); return sent   # baseline stays → retried
        await store.execute("INSERT INTO hub_milestone_alerts(symbol,milestone,alerted_at) VALUES($1,$2,NOW()) ON CONFLICT(symbol,milestone) DO UPDATE SET alerted_at=NOW()", symbol, level)
        HUB.note_post("price"); sent += 1
        log.info("Hub price alert: %s", caption)
    await save_baseline(store, symbol, bucket, price)
    return sent


async def in_cooldown(store: Any, symbol: str, level: float) -> bool:
    return bool(await store.fetchval("SELECT 1 FROM hub_milestone_alerts WHERE symbol=$1 AND milestone=$2 AND alerted_at > NOW() - make_interval(hours => $3)",
                                     symbol, level, MILESTONE_COOLDOWN_HOURS))


async def save_baseline(store: Any, symbol: str, milestone: float, price: float) -> None:
    await store.execute("UPDATE hub_coins SET last_milestone=$2, last_price=$3, updated_at=NOW() WHERE symbol=$1", symbol, milestone, price)


async def price_pass() -> None:
    """One sweep over all configured coins (called every ~40 s)."""
    store, ch = await HUB.ensure_store(), await HUB.channel()
    if store is None or ch is None: return
    for row in await store.fetch("SELECT * FROM hub_coins ORDER BY symbol"):
        snap = await fetch_snapshot(row["symbol"])
        if snap is None: continue
        try:
            await check_flash_drop(ch, store, row, snap)
            await check_milestones(ch, store, row, snap)
        except ChannelLost as exc:
            await HUB.mark_lost(str(exc)); return
        except Exception as exc:  # noqa: BLE001 - one coin must not stop the others
            log.exception("Hub price check failed for %s: %s", row["symbol"], exc)
            HUB.note_error("price", str(exc))


# ================================================================= economic events (Forex Factory)
_cal_cache: dict[str, Any] = {"fetched_at": 0.0, "events": []}


def ff_parse_events(page: str) -> list[dict[str, Any]]:
    """High-impact events of the configured currencies from the JSON Forex Factory embeds in its calendar page."""
    events: list[dict[str, Any]] = []
    m = re.search(r"days:\s*(\[[\s\S]*?\])\s*,\s*time:", page or "")
    if not m: return events
    try: days = json.loads(m.group(1))
    except Exception as exc: log.warning("Forex Factory JSON unreadable: %s", exc); return events  # noqa: BLE001
    for day in days:
        for ev in day.get("events") or []:
            if str(ev.get("impactName", "")).lower() != EVENT_MIN_IMPACT or ev.get("currency") not in EVENT_CURRENCIES: continue
            if not ev.get("dateline") or not str(ev.get("name") or "").strip(): continue
            events.append({"ff_id": ev.get("id"), "name": str(ev["name"]).strip(), "dateline": int(ev["dateline"]), "currency": str(ev.get("currency") or ""),
                           "forecast": str(ev.get("forecast") or "").strip(), "previous": str(ev.get("previous") or "").strip(), "actual": str(ev.get("actual") or "").strip()})
    return events


async def fetch_economic_events(force: bool = False, session: aiohttp.ClientSession | None = None) -> list[dict[str, Any]]:
    now = time.time()
    if not force and _cal_cache["fetched_at"] and _cal_cache["events"] and now - _cal_cache["fetched_at"] < EVENT_CAL_REFRESH_SECONDS:
        return list(_cal_cache["events"])
    nxt = datetime.now(timezone.utc) + timedelta(days=1)
    urls = [EVENT_CALENDAR_BASE, f"{EVENT_CALENDAR_BASE}?week={nxt.strftime('%b').lower()}{nxt.day}.{nxt.year}"]
    merged: dict[Any, dict[str, Any]] = {}
    own = session is None
    session = session or aiohttp.ClientSession(headers=HTTP_HEADERS)
    try:
        for url in urls:
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    resp.raise_for_status(); page = await resp.text()
                for ev in ff_parse_events(page): merged[(ev["ff_id"], ev["dateline"])] = ev
            except Exception as exc:  # noqa: BLE001
                log.warning("Event calendar fetch failed (%s): %s", url, exc)
    finally:
        if own: await session.close()
    horizon = now + EVENT_HORIZON_HOURS * 3600
    events = sorted((e for e in merged.values() if now - EVENT_IMPACT_DELAY * 60 <= e["dateline"] <= horizon), key=lambda e: e["dateline"])
    if events or merged:
        _cal_cache["fetched_at"], _cal_cache["events"] = now, events        # on failure the old cache stays
    return list(events)


PRE_PROMPT = """তুমি একজন ক্রিপ্টো মার্কেট অ্যানালিস্ট। নিচে অর্থনৈতিক ইভেন্টের তথ্য:
নাম: {name} | মুদ্রা: {currency} | ইমপ্যাক্ট: High
বাংলাদেশ সময়: {bd_time} | পূর্বাভাস: {forecast} | পূর্বের: {previous}

১২০-১৮০ অক্ষরের বাংলা সংক্ষেপ লেখো যাতে থাকে:
(১) এই ইভেন্ট কী এবং কয়টায় (বাংলাদেশ সময়) হচ্ছে;
(২) ফোরকাস্টের তুলনায় ফল বেশি হলে বা কম হলে কী হতে পারে, কোনটা বুলিশ, কোনটা বিয়ারিশ;
(৩) নিশ্চয়তার ভাষা নয়, "হতে পারে" বা "সম্ভাবনা" ধরনের শব্দ।
শুধু বাংলা প্লেইন টেক্সট (markdown নয়), সর্বোচ্চ ৪০০ অক্ষর।"""

IMPACT_PROMPT = """তুমি ক্রিপ্টো মার্কেট অ্যানালিস্ট। "{name}" ইভেন্ট এইমাত্র শেষ হয়েছে।
আসল ফল: {actual} | পূর্বাভাস: {forecast} | পূর্বের: {previous}
ইভেন্টের আগে থেকে এখন: BTC {btc_line} | ETH {eth_line}

১২০-১৮০ অক্ষরের বাংলা সংক্ষেপ লেখো:
(১) ফল পূর্বাভাসের সাথে তুলনা করে এক লাইনে কী এলো;
(২) বাজার কেন এভাবে রিঅ্যাক্ট করল;
(৩) সম্ভাব্য পরবর্তী প্রভাব। শুধু বাংলা প্লেইন টেক্সট, সর্বোচ্চ ৪০০ অক্ষর।"""

MARKET_PROMPT = """তুমি ক্রিপ্টো ও গ্লোবাল মার্কেট অ্যানালিস্ট। এখন ইউএস বাজার খুলেছে।
সেক্টর: {sectors}
টপ গেইনার: {gainers}
টপ লুজার: {losers}
বাংলায় সংক্ষিপ্ত বিশ্লেষণ লেখো, সর্বোচ্চ ২৫০ অক্ষর, ৩-৪টি ছোট লাইনে:
কোন দিক শক্ত বা দুর্বল, টাকা কোথায় গেছে, বিটকয়েন ও ক্রিপ্টোতে কী প্রভাব পড়তে পারে।
শুধু বিশ্লেষণের লেখা ফেরত দাও, কোনো শিরোনাম, বুলেট-চিহ্ন বা কোড ছাড়া।"""


async def gemini_text(prompt: str) -> str | None:
    """Short Bengali text from Gemini, or None so callers can use their template (an alert never waits on Gemini)."""
    if HUB.gemini is None: return None
    try:
        text = await HUB.gemini.generate(prompt)
    except GeminiUnavailable:
        return None
    return text[:900] if len(text) >= 40 else None


def pre_event_message(ev: dict[str, Any], analysis: str, bd_time: str, follow_html: str) -> str:
    return ("🔔 <b>ইভেন্ট অ্যালার্ট: " + esc(ev["name"]) + "</b>\n📅 <b>বাংলাদেশ সময়: " + bd_time + "</b>\n💱 " + esc(ev["currency"]) +
            " | 📌 পূর্বাভাস: " + esc(ev["forecast"] or "—") + " | পূর্বের: " + esc(ev["previous"] or "—") + "\n\n" + esc(analysis) +
            "\n\n⚠️ ইভেন্ট শেষ হলে ফলাফল ও মার্কেট-ইমপ্যাক্ট এখানেই পোস্ট হবে।\n" + follow_html)


def impact_message(ev: dict[str, Any], analysis: str, before: dict[str, float | None], after: dict[str, float | None], follow_html: str) -> str:
    lines = ["✅ <b>" + esc(ev["name"]) + " — ফলাফল ও মার্কেট-ইমপ্যাক্ট</b>"]
    if ev.get("actual"):
        lines.append("📌 আসল: <b>" + esc(ev["actual"]) + "</b> | পূর্বাভাস: " + esc(ev["forecast"] or "—") + " | পূর্বের: " + esc(ev["previous"] or "—"))
    for tag in ("BTC", "ETH"):
        b, a = before.get(tag), after.get(tag)
        if a is None: continue
        if b is not None and b > 0:
            pct = (a - b) / b * 100.0
            lines.append(f"{'📈' if pct >= 0 else '📉'} {tag}: {pct:+.2f}% (${b:,.0f} → ${a:,.0f})")
        else: lines.append(f"🔹 {tag} এখন: ${a:,.0f}")
    return "\n".join(lines + ["", esc(analysis), "", follow_html])


def event_key(ev: dict[str, Any]) -> str:
    return f"{ev['ff_id']}_{ev['dateline']}"


async def get_event_row(store: Any, ev: dict[str, Any], now: float | None = None) -> Any:
    """Row for this event (created on first sight). An event that already ended while the bot was off starts as finished."""
    now = time.time() if now is None else now
    start_stage = 3 if now >= ev["dateline"] + EVENT_IMPACT_DELAY * 60 else 0
    await store.execute("INSERT INTO hub_events(event_key,name,event_time_utc,stage,forecast,previous,currency) VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT DO NOTHING",
                        event_key(ev), ev["name"], ev["dateline"], start_stage, ev["forecast"], ev["previous"], ev["currency"])
    return await store.fetchrow("SELECT * FROM hub_events WHERE event_key=$1", event_key(ev))


async def do_pre_alert(ch: Channel, store: Any, ev: dict[str, Any]) -> None:
    pre = {"BTC": await spot_price("BTC/USDT"), "ETH": await spot_price("ETH/USDT")}
    bd_time = bd_time_str(ev["dateline"])
    analysis = await gemini_text(PRE_PROMPT.format(name=ev["name"], currency=ev["currency"], bd_time=bd_time, forecast=ev["forecast"] or "—", previous=ev["previous"] or "—")) or (
        f"{ev['name']}: বাংলাদেশ সময় {bd_time} এ {ev['currency']}-এর হাই-ইমপ্যাক্ট ইভেন্ট। পূর্বাভাস {ev['forecast'] or '—'}, পূর্বের {ev['previous'] or '—'}। "
        "ফলাফল বাজারে তীব্র প্রভাব ফেলতে পারে। পূর্বাভাসের তুলনায় বেশি হলে বিয়ারিশ, কম হলে বুলিশ প্রতিক্রিয়ার সম্ভাবনা।")
    msg = pre_event_message(ev, analysis, bd_time, (await HUB.footer()).html())
    mid = await ch.send_text(msg)
    if mid is None:
        log.warning("Hub event T-60 not sent, retrying: %s", ev["name"]); return
    await ch.pin(mid)
    await store.execute("UPDATE hub_events SET stage=1, pinned_msg_id=$2, pre_msg=$3, pre_prices=$4 WHERE event_key=$1", event_key(ev), mid, msg, json.dumps(pre))
    HUB.note_post("event"); log.info("Hub event T-60 + pin: %s @ %s", ev["name"], bd_time)


async def do_t30_update(ch: Channel, store: Any, ev: dict[str, Any]) -> None:
    row = await store.fetchrow("SELECT * FROM hub_events WHERE event_key=$1", event_key(ev))
    if int(row["stage"]) < 1:                                   # T-60 never went out: send it now
        await do_pre_alert(ch, store, ev)
        row = await store.fetchrow("SELECT * FROM hub_events WHERE event_key=$1", event_key(ev))
        if int(row["stage"]) < 1 or row["pinned_msg_id"] is None: return
    mid = row["pinned_msg_id"]
    text = f"⚠️ <b>৩০ মিনিট বাকি!</b> (ঘটনা: {bd_time_str(ev['dateline'])})\n\n" + (row["pre_msg"] or "")
    if not await ch.edit(mid, text): log.warning("Hub event T-30 edit failed, retrying: %s", ev["name"]); return
    await ch.pin(mid)                                           # re-pin: an edit alone sends no notification
    await store.execute("UPDATE hub_events SET stage=2 WHERE event_key=$1", event_key(ev))
    log.info("Hub event T-30 edit + re-pin: %s", ev["name"])


async def do_impact(ch: Channel, store: Any, ev: dict[str, Any]) -> None:
    row = await store.fetchrow("SELECT * FROM hub_events WHERE event_key=$1", event_key(ev))
    if not ev.get("actual"):                                    # the actual figure may only be in a fresh calendar
        for e2 in await fetch_economic_events(force=True):
            if (e2["ff_id"], e2["dateline"]) == (ev["ff_id"], ev["dateline"]): ev = e2; break
    try: before = json.loads(row["pre_prices"] or "{}")
    except ValueError: before = {}
    after = {"BTC": await spot_price("BTC/USDT"), "ETH": await spot_price("ETH/USDT")}
    def delta(tag: str) -> str:
        b, a = before.get(tag), after.get(tag)
        return "দাম পাওয়া যায়নি" if not b or a is None or b <= 0 else f"{(a - b) / b * 100.0:+.2f}% (${b:,.0f} → ${a:,.0f})"
    analysis = await gemini_text(IMPACT_PROMPT.format(name=ev["name"], actual=ev.get("actual") or "(ঘোষণা হয়নি)", forecast=ev.get("forecast") or "—",
                                                      previous=ev.get("previous") or "—", btc_line=delta("BTC"), eth_line=delta("ETH"))) or (
        "ইভেন্টের ফলাফলের সাথে সাথে বিটকয়েন ও ইথেরিয়ামের দামে তাৎক্ষণিক প্রতিক্রিয়া দেখা গেছে। উপরের শতাংশগুলো ইভেন্টের আগে-পরের তুলনা। পরবর্তী কয়েক ঘণ্টা বাজার পর্যবেক্ষণে থাকুন।")
    if not await ch.send_text(impact_message(ev, analysis, before, after, (await HUB.footer()).html())):
        log.warning("Hub event result not sent, retrying: %s", ev["name"]); return
    if row["pinned_msg_id"]: await ch.unpin(row["pinned_msg_id"])
    await store.execute("UPDATE hub_events SET stage=3, actual=$2 WHERE event_key=$1", event_key(ev), ev.get("actual") or "")
    HUB.note_post("event"); log.info("Hub event result + unpin: %s", ev["name"])


async def check_economic_events(now: float | None = None) -> None:
    store, ch = await HUB.ensure_store(), await HUB.channel()
    if store is None or ch is None: return
    events = await fetch_economic_events()
    now = time.time() if now is None else now
    for ev in events:
        try:
            row = await get_event_row(store, ev, now)
            stage = int(row["stage"])
            if stage >= 3: continue
            if now >= ev["dateline"] + EVENT_IMPACT_DELAY * 60: await do_impact(ch, store, ev)
            elif now >= ev["dateline"] - EVENT_ALERT_LEAD_2 * 60: await do_t30_update(ch, store, ev)
            elif now >= ev["dateline"] - EVENT_ALERT_LEAD_1 * 60 and stage < 1: await do_pre_alert(ch, store, ev)
        except ChannelLost as exc:
            await HUB.mark_lost(str(exc)); return
        except Exception as exc:  # noqa: BLE001
            log.exception("Hub event failed (%s): %s", ev.get("name"), exc); HUB.note_error("event", str(exc))


# ================================================================= morning digest
def digest_text(events: list[dict[str, Any]], label: str, follow_html: str) -> str:
    lines = [f"📋 <b>সুপ্রভাত, আজকের ({label}) high-impact ইভেন্ট</b>", ""]
    if events:
        for ev in events:
            lines.append(f"🇺🇸 <b>{esc(bd_time_str(ev['dateline']))}</b> — <b>{esc(ev['name'])}</b>")
            lines.append(f"   পূর্বাভাস: {esc(ev.get('forecast') or '—')} | পূর্বের: {esc(ev.get('previous') or '—')}")
    else:
        lines.append("আজ ডলারের ক্যালেন্ডারে কোনো high-impact ইভেন্ট নেই।")
    return "\n".join(lines + ["", "⏰ ইভেন্টের ১ ঘণ্টা আগে বিস্তারিত বিশ্লেষণসহ অ্যালার্ট যাবে।", follow_html])


async def check_morning_digest(now_bd: datetime | None = None) -> bool:
    store, ch = await HUB.ensure_store(), await HUB.channel()
    if store is None or ch is None: return False
    now_bd = now_bd or datetime.now(BD_TZ)
    try: start_hour = int(await store.get("digest_hour"))
    except (TypeError, ValueError): start_hour = 9
    if not (start_hour <= now_bd.hour < 12): return False
    today = now_bd.date()
    events = await fetch_economic_events()
    if not events and not _cal_cache.get("fetched_at"): return False      # calendar never loaded yet: wait
    name = f"day:digest:{today.isoformat()}"
    if not await store.claim(name): return False
    todays = sorted((e for e in events if datetime.fromtimestamp(e["dateline"], tz=timezone.utc).astimezone(BD_TZ).date() == today), key=lambda e: e["dateline"])
    try: mid = await ch.send_text(digest_text(todays, day_label(today), (await HUB.footer()).html()))
    except ChannelLost: await store.release(name); raise
    if not mid: await store.release(name); log.warning("Hub digest not sent, will retry inside the window"); return False
    HUB.note_post("digest"); log.info("Hub morning digest sent (%d events)", len(todays))
    return True


# ================================================================= US market-open heatmap
US_SECTORS = [("XLK", "TECHNOLOGY"), ("XLF", "FINANCIALS"), ("XLE", "ENERGY"), ("XLV", "HEALTH CARE"), ("XLY", "CONS DISCRETIONARY"),
              ("XLP", "CONS STAPLES"), ("XLI", "INDUSTRIALS"), ("XLC", "COMM SERVICES"), ("XLU", "UTILITIES"), ("XLRE", "REAL ESTATE"),
              ("XLB", "MATERIALS")]
US_MEGACAPS = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA", "AVGO", "BRK-B", "JPM", "LLY", "JNJ",
               "V", "MA", "WMT", "XOM", "UNH", "HD", "PG", "COST", "ORCL", "BAC", "KO", "NFLX"]
YAHOO_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36", "Accept": "*/*"}
YAHOO_GAP = 0.3                       # courtesy pause between Yahoo requests


def ny_now(now_utc: datetime | None = None) -> tuple[datetime, int]:
    """New York wall-clock time (naive) and its UTC offset, DST rules built in (no tz database needed)."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    def nth_sunday(month: int, n: int) -> datetime:
        first = datetime(now.year, month, 1, tzinfo=timezone.utc)
        return first + timedelta(days=(6 - first.weekday()) % 7) + timedelta(weeks=n - 1)
    dst_start, dst_end = nth_sunday(3, 2).replace(hour=7), nth_sunday(11, 1).replace(hour=6)
    offset = -4 if dst_start <= now < dst_end else -5
    return (now + timedelta(hours=offset)).replace(tzinfo=None), offset


def market_window_open(now_ny: datetime, days: str = "monday") -> bool:
    wd = now_ny.weekday()
    if (days == "monday" and wd != 0) or (days != "monday" and wd >= 5): return False
    t = now_ny.hour * 60 + now_ny.minute
    return US_MARKET_OPEN_START[0] * 60 + US_MARKET_OPEN_START[1] <= t < US_MARKET_OPEN_END[0] * 60 + US_MARKET_OPEN_END[1]


async def _chart_pct(session: aiohttp.ClientSession, symbol: str) -> tuple[float | None, float | None]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1d&interval=1d"
    for attempt in range(2):
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                resp.raise_for_status(); meta = (await resp.json(content_type=None))["chart"]["result"][0]["meta"]
            price = float(meta["regularMarketPrice"]); prev = float(meta.get("chartPreviousClose") or meta.get("previousClose") or 0)
            return (round((price / prev - 1.0) * 100.0, 2) if prev > 0 else None), price
        except Exception as exc:  # noqa: BLE001
            if attempt == 0: await asyncio.sleep(0.8)
            else: log.debug("Yahoo fetch failed (%s): %s", symbol, exc)
    return None, None


async def fetch_us_market_data() -> dict[str, Any] | None:
    """Sector ETFs + megacaps. None on a holiday/weekend (market not REGULAR) or when too much is missing."""
    async with aiohttp.ClientSession(headers=YAHOO_HEADERS) as session:
        try:
            async with session.get("https://query1.finance.yahoo.com/v8/finance/chart/SPY?range=1d&interval=1d", timeout=aiohttp.ClientTimeout(total=10)) as resp:
                resp.raise_for_status(); spy = (await resp.json(content_type=None))["chart"]["result"][0]["meta"]
        except Exception as exc:  # noqa: BLE001
            log.warning("Yahoo SPY failed, skipping market post: %s", exc); return None
        if spy.get("marketState") != "REGULAR":
            log.info("US market not open (%s), skipping", spy.get("marketState")); return None
        sectors, megas = [], []
        for sym, name in US_SECTORS:
            pct, _ = await _chart_pct(session, sym); sectors.append({"sym": sym, "name": name, "pct": pct}); await asyncio.sleep(YAHOO_GAP)
        for sym in US_MEGACAPS:
            pct, price = await _chart_pct(session, sym); megas.append({"sym": sym, "pct": pct, "price": price}); await asyncio.sleep(YAHOO_GAP)
    if sum(s["pct"] is not None for s in sectors) < 8 or sum(m["pct"] is not None for m in megas) < 16:
        log.warning("US market data incomplete, skipping"); return None
    return {"state": "REGULAR", "sectors": sectors, "megas": megas}


def _rank(data: dict[str, Any]) -> tuple[list[dict], list[dict]]:
    return (sorted((s for s in data["sectors"] if s["pct"] is not None), key=lambda s: -s["pct"]),
            sorted((m for m in data["megas"] if m["pct"] is not None), key=lambda m: -m["pct"]))


async def market_analysis(data: dict[str, Any]) -> str:
    secs, meg = _rank(data)
    prompt = MARKET_PROMPT.format(sectors=", ".join(f"{s['sym']} {s['pct']:+.2f}%" for s in secs), gainers=", ".join(f"{m['sym']} {m['pct']:+.2f}%" for m in meg[:5]),
                                  losers=", ".join(f"{m['sym']} {m['pct']:+.2f}%" for m in meg[-5:][::-1]))
    text = await gemini_text(prompt)
    if text: return text
    top, worst = (secs[0] if secs else None), (secs[-1] if secs else None)
    return ("আজ মার্কেটে " + (f"{top['sym']} নেতৃত্বে {top['pct']:+.2f}% " if top else "") + "দিকে শক্তি" +
            (f"; {worst['sym']} সবচেয়ে দুর্বল ({worst['pct']:+.2f}%)." if worst else ".") + " রিস্ক-সেন্টিমেন্টের সাথে সামঞ্জস্য রেখে ক্রিপ্টোতে সতর্ক থাকুন।")


def market_caption(data: dict[str, Any], analysis: str, label: str, open_bd: str, follow_html: str) -> str:
    secs, meg = _rank(data)
    head = [f"📊 <b>ইউএস মার্কেট ওপেন, {label}</b>", f"🕘 <b>BD সময় {open_bd}</b>", ""]
    if secs:
        head += ["🟢 সেক্টরে সবচেয়ে বেশি: " + " · ".join(f"{s['sym']} {s['pct']:+.2f}%" for s in secs[:3]),
                 "🔴 সেক্টরে সবচেয়ে কম: " + " · ".join(f"{s['sym']} {s['pct']:+.2f}%" for s in secs[-3:])]
    if meg:
        head += ["", "🏆 <b>টপ গেইনার:</b> " + " · ".join(f"{m['sym']} {m['pct']:+.2f}%" for m in meg[:4]),
                 "📉 <b>টপ লুজার:</b> " + " · ".join(f"{m['sym']} {m['pct']:+.2f}%" for m in meg[-4:][::-1])]
    def compose(an: str) -> str:
        return "\n".join(head + ["", "💭 " + esc(an), "", f"⚠️ এই পিন {US_MARKET_PIN_HOURS} ঘণ্টা পর নিজে থেকেই সরে যাবে।", follow_html])
    caption = compose(analysis)
    if len(caption) > 1024:                                     # Telegram's photo-caption limit
        allowed = max(60, 1024 - len(compose("")))
        caption = compose(analysis[:allowed - 1] + "…")
    return caption


def _font(size: int) -> Any:
    from matplotlib import font_manager
    try:
        path = font_manager.findfont(font_manager.FontProperties(family="DejaVu Sans", weight="bold"), fallback_to_default=True)
        return ImageFont.truetype(path, size)
    except Exception:  # noqa: BLE001
        try: return ImageFont.load_default(size=size)
        except TypeError: return ImageFont.load_default()


def render_heatmap(sectors: list[dict], megas: list[dict], label: str) -> bytes | None:
    try:
        W, H = 1280, 960
        img = Image.new("RGB", (W, H), (18, 20, 25)); d = ImageDraw.Draw(img)
        def color_for(pct: float | None) -> tuple[int, int, int]:
            if pct is None: return (45, 48, 55)
            t = max(-1.0, min(1.0, pct / 3.0)); dark = (28, 30, 36)
            target = (0, 200, 83) if t >= 0 else (235, 60, 60); k = 0.25 + 0.75 * abs(t)
            return tuple(int(dark[i] + (target[i] - dark[i]) * k) for i in range(3))  # type: ignore[return-value]
        def fit_text(text: str, max_w: int, start: int) -> Any:
            size = start
            while size > 12:
                f = _font(size)
                if d.textbbox((0, 0), text, font=f)[2] <= max_w: return f
                size -= 2
            return _font(12)
        d.text((24, 16), "US MARKET HEATMAP", font=_font(30), fill=(255, 255, 255))
        d.text((24, 56), f"Sectors (ETF) & MegaCaps, {label}", font=_font(17), fill=(150, 155, 165))
        gy, cols, gap = 92, 6, 6
        tw, th = (W - 48 - gap * (cols - 1)) // cols, 108
        d.text((24, gy - 2), "SECTORS", font=_font(14), fill=(150, 155, 165)); gy += 22
        for i, (sym, name) in enumerate(US_SECTORS):
            r, c = divmod(i, cols); x, y = 24 + c * (tw + gap), gy + r * (th + gap)
            pct = next((s["pct"] for s in sectors if s["sym"] == sym), None)
            d.rectangle([x, y, x + tw, y + th], fill=color_for(pct))
            d.text((x + 8, y + 14), sym, font=fit_text(sym, tw - 16, 40), fill=(255, 255, 255))
            d.text((x + 8, y + 64), f"{pct:+.2f}%" if pct is not None else "—", font=_font(24), fill=(255, 255, 255))
            d.text((x + 8, y + th - 18), name, font=_font(12), fill=(225, 228, 235))
        gy = gy + 2 * (th + gap) + 26
        d.text((24, gy - 2), "TOP MEGACAPS", font=_font(14), fill=(150, 155, 165)); gy += 22
        th2 = 118
        for i, sym in enumerate(US_MEGACAPS):
            r, c = divmod(i, cols); x, y = 24 + c * (tw + gap), gy + r * (th2 + gap)
            m = next((m for m in megas if m["sym"] == sym), None); pct = m["pct"] if m else None
            d.rectangle([x, y, x + tw, y + th2], fill=color_for(pct))
            d.text((x + 8, y + 16), sym, font=fit_text(sym, tw - 16, 34), fill=(255, 255, 255))
            d.text((x + 8, y + 68), f"{pct:+.2f}%" if pct is not None else "—", font=_font(26), fill=(255, 255, 255))
            if m and m.get("price"): d.text((x + 8, y + 98), f"${m['price']:,.2f}", font=_font(14), fill=(230, 232, 238))
        ly, lx = H - 46, W // 2 - 7 * 44 // 2
        for lb, pc in zip(["-3%", "-2%", "-1%", "0%", "+1%", "+2%", "+3%"], [-3, -2, -1, 0, 1, 2, 3]):
            d.rectangle([lx, ly, lx + 42, ly + 26], fill=color_for(pc)); d.text((lx + 6, ly + 4), lb, font=_font(14), fill=(255, 255, 255)); lx += 44
        buf = io.BytesIO(); img.save(buf, format="PNG")
        return buf.getvalue()
    except Exception as exc:  # noqa: BLE001
        log.warning("Heatmap render failed: %s", exc)
        return None


async def unpin_expired_market_posts(ch: Channel, store: Any, now: float | None = None) -> None:
    cutoff = (time.time() if now is None else now) - US_MARKET_PIN_HOURS * 3600
    for row in await store.fetch("SELECT message_id FROM hub_market_posts WHERE pinned AND posted_at <= $1", cutoff):
        await ch.unpin(row["message_id"])                      # already unpinned by someone else is fine: the flag is closed either way
        await store.execute("UPDATE hub_market_posts SET pinned=FALSE WHERE message_id=$1", row["message_id"])


async def check_us_market_open(now_utc: datetime | None = None) -> bool:
    store, ch = await HUB.ensure_store(), await HUB.channel()
    if store is None or ch is None: return False
    await unpin_expired_market_posts(ch, store)
    now_ny, offset = ny_now(now_utc)
    if not market_window_open(now_ny, await store.get("us_market_days") or "monday"): return False
    today = now_ny.date().isoformat()
    name = f"day:usopen:{today}"
    if not await store.claim(name): return False                # today's post already went out (or is being made)
    try:
        data = await fetch_us_market_data()
        if not data: await store.release(name); return False   # holiday / no data: look again next pass inside the window
        label = f"{bn_num(now_ny.day)} {BD_MONTHS[now_ny.month]} {bn_num(now_ny.year)}"
        analysis = await market_analysis(data)
        caption = market_caption(data, analysis, label, "রাত ৭:৩০" if offset == -4 else "রাত ৮:৩০", (await HUB.footer()).html())
        img = await asyncio.to_thread(render_heatmap, data["sectors"], data["megas"], label)
        if not img: await store.release(name); return False
        mid = await ch.send_photo(img, caption, filename="us_market_heatmap.png")
        if not mid: await store.release(name); return False
    except ChannelLost:
        await store.release(name); raise
    except Exception:
        await store.release(name); raise
    pinned = False
    if await store.fetchval("SELECT 1 FROM hub_events WHERE stage IN (1,2) LIMIT 1"): log.info("Event pin active: market post stays unpinned")
    else: pinned = await ch.pin(mid)
    await store.execute("INSERT INTO hub_market_posts(message_id,posted_at,day,pinned) VALUES($1,$2,$3,$4)", mid, time.time(), today, pinned)
    HUB.note_post("market"); log.info("Hub US market-open post sent (%s, pinned=%s)", today, pinned)
    return True


async def housekeeping_pass() -> None:
    """Everything minute-by-minute that is not price: digest, US market open, neutral-news cleanup."""
    import hub_news
    for step in (check_morning_digest, check_us_market_open, hub_news.news_housekeeping):
        try: await step()
        except ChannelLost as exc: await HUB.mark_lost(str(exc)); return
        except Exception as exc:  # noqa: BLE001 - steps are independent
            log.exception("Hub housekeeping step %s failed: %s", step.__name__, exc)
