"""Settings and recipes kept on disk in the data/ folder.

Everything the bot needs to remember between restarts lives here:
the Gemini API key, the chosen models, the proxy list and the saved recipes.
"""
import json
import re
import threading
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
SETTINGS_FILE = DATA_DIR / "settings.json"
RECIPES_DIR = DATA_DIR / "recipes"
SHOTS_DIR = DATA_DIR / "screenshots"
ACCOUNTS_FILE = DATA_DIR / "accounts.json"
EMAILS_FILE = DATA_DIR / "backup_emails.json"
ID_PHOTO_FILE = DATA_DIR / "id_photo.jpg"
ID_PHOTOS_DIR = DATA_DIR / "id_photos"

DEFAULTS = {
    "gemini_api_key": "",
    "main_model": "",
    "backup_model": "",
    "proxies": [],          # list of proxy strings exactly as the user typed them
    "active_proxy": None,   # index into proxies, or None for home internet
    "use_recipes": True,
    "last_profile": {},     # first/last name, date of birth from the previous sign up
    "id_photos": [],        # saved ID photos (primary + backup photos)
    "active_id_photo": "",  # id of preferred/active ID photo
    "verify_method": "id_photo",  # "id_photo" or "card"
    "gmail_address": "",          # main Gmail inbox for auto OTP reading
    "gmail_app_password": "",     # 16-char Gmail App Password (IMAP)
    "gmail_auto_otp": True,       # auto-read 6-digit verification codes from Gmail
    "id_photo_cooldowns": {},  # photo_id -> unix timestamp when 5-day cooldown ends
    "last_card": {},        # credit card details for age confirmation from the previous sign up
    "cards": [],            # saved credit cards (primary + backup cards)
    "card_cooldowns": {},   # card digits -> unix timestamp when 10-day cooldown ends
    "last_referral": "",    # referral / invite code from the previous sign up
    "last_url": "",         # site link from the previous sign up
    "auto_saved_details": False,  # auto-fill saved name/dob/id_photo/referral and start right after email
    "site_guides": {},      # domain -> step-by-step notes for the AI, added from Telegram
    "auto_switch": False,   # move to the next proxy when the active one has no connection
    "require_proxy": False,  # block direct Wi-Fi/mobile IP if no proxy is active
    "dead_proxies": [],     # proxies that failed a connection test, waiting for the user to delete
    "proxy_cooldowns": {},  # proxy string -> unix timestamp when cooldown ends
    "proxy_fail_counts": {},  # proxy string -> consecutive failed check rounds
}

_lock = threading.Lock()


def _ensure_dirs():
    for d in (DATA_DIR, RECIPES_DIR, SHOTS_DIR, ID_PHOTOS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def load() -> dict:
    _ensure_dirs()
    with _lock:
        if SETTINGS_FILE.exists():
            try:
                data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                data = {}
        else:
            data = {}
    merged = dict(DEFAULTS)
    merged.update(data)
    return merged


def save(data: dict) -> None:
    _ensure_dirs()
    with _lock:
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(SETTINGS_FILE)


def get(key):
    return load().get(key, DEFAULTS.get(key))


def set(key, value) -> None:  # noqa: A001 (simple name on purpose)
    data = load()
    data[key] = value
    save(data)


# ---------------------------------------------------------------- proxies

def active_proxy_string():
    data = load()
    idx = data.get("active_proxy")
    proxies = data.get("proxies") or []
    if idx is None or idx < 0 or idx >= len(proxies):
        return None
    return proxies[idx]


def proxy_cooldown_remaining(raw: str, data: dict | None = None, now: float | None = None) -> int:
    """Seconds remaining in cooldown for a proxy, or 0 if ready to use."""
    if not raw:
        return 0
    data = load() if data is None else data
    until = (data.get("proxy_cooldowns") or {}).get(raw)
    if not until:
        return 0
    rem = int(until - (time.time() if now is None else now))
    return rem if rem > 0 else 0


def set_proxy_cooldown(raw: str, seconds: int) -> None:
    """Put a proxy on cooldown for `seconds` and prune expired entries."""
    if not raw or seconds <= 0:
        return
    now = time.time()
    data = load()
    proxies = data.get("proxies") or []
    cooldowns = {k: v for k, v in (data.get("proxy_cooldowns") or {}).items()
                 if v > now and k in proxies}
    cooldowns[raw] = now + seconds
    data["proxy_cooldowns"] = cooldowns
    save(data)


def clear_proxy_cooldown(raw: str) -> None:
    """Remove cooldown from a proxy (used when the user manually selects it)."""
    if not raw:
        return
    data = load()
    cooldowns = data.get("proxy_cooldowns") or {}
    if raw in cooldowns:
        cooldowns.pop(raw, None)
        data["proxy_cooldowns"] = cooldowns
        save(data)


def record_proxy_fail(raw: str) -> int:
    """Increment consecutive failure count for a proxy and return the new count."""
    if not raw:
        return 0
    data = load()
    counts = dict(data.get("proxy_fail_counts") or {})
    counts[raw] = int(counts.get(raw, 0)) + 1
    data["proxy_fail_counts"] = counts
    save(data)
    return counts[raw]


def reset_proxy_fail(raw: str) -> None:
    """Clear consecutive failure count when a proxy succeeds."""
    if not raw:
        return
    data = load()
    counts = dict(data.get("proxy_fail_counts") or {})
    if raw in counts:
        counts.pop(raw, None)
        data["proxy_fail_counts"] = counts
        save(data)


def next_available_proxy_index(after_raw: str | None = None, data: dict | None = None) -> int | None:
    """Index of the next proxy not on cooldown (wrapping around), or None if all are cooling down."""
    data = load() if data is None else data
    proxies = data.get("proxies") or []
    if not proxies:
        return None
    now = time.time()
    start = (proxies.index(after_raw) + 1) % len(proxies) if after_raw in proxies else 0
    for offset in range(len(proxies)):
        idx = (start + offset) % len(proxies)
        if proxy_cooldown_remaining(proxies[idx], data, now) == 0:
            return idx
    return None


def soonest_available_proxy(data: dict | None = None) -> tuple[int, int] | None:
    """Return (index, remaining_seconds) for the proxy that will come off cooldown soonest."""
    data = load() if data is None else data
    proxies = data.get("proxies") or []
    if not proxies:
        return None
    now = time.time()
    best = None
    for idx, p in enumerate(proxies):
        rem = proxy_cooldown_remaining(p, data, now)
        if best is None or rem < best[1]:
            best = (idx, rem)
    return best


# ---------------------------------------------------------------- recipes

MAX_RECIPE_VARIANTS = 8


def _domain_file(domain: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9.\-]", "_", domain.lower())
    return RECIPES_DIR / f"{safe}.json"


def _steps_signature(steps: list[dict]) -> str:
    sig = [
        (st.get("action"), st.get("locator"), st.get("value", ""), st.get("key", ""))
        for st in (steps or [])
    ]
    return json.dumps(sig, sort_keys=True, ensure_ascii=False)


def _extract_variants(r: dict | None) -> list[dict]:
    if not isinstance(r, dict):
        return []
    if isinstance(r.get("variants"), list):
        return [v for v in r["variants"] if isinstance(v, dict) and v.get("steps")]
    if isinstance(r.get("steps"), list) and r["steps"]:
        return [{"saved_at": r.get("saved_at", ""), "steps": r["steps"]}]
    return []


def load_recipe(domain: str):
    _ensure_dirs()
    f = _domain_file(domain)
    if not f.exists():
        return None
    try:
        r = json.loads(f.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    variants = _extract_variants(r)
    if not variants:
        return None
    r["variants"] = variants
    r["steps"] = variants[-1]["steps"]
    return r


def save_recipe(domain: str, recipe: dict) -> None:
    _ensure_dirs()
    _domain_file(domain).write_text(
        json.dumps(recipe, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def add_recipe_variant(domain: str, start_url: str, steps: list[dict], verify_method: str = "") -> tuple[int, bool]:
    """Save a successful step sequence without erasing other working variants for this site."""
    _ensure_dirs()
    if not steps:
        return 0, False
    existing = load_recipe(domain) or {"domain": domain}
    variants = _extract_variants(existing)
    sig = _steps_signature(steps)
    now_str = time.strftime("%Y-%m-%d %H:%M")

    is_new = True
    kept = []
    for v in variants:
        if _steps_signature(v.get("steps", [])) == sig:
            is_new = False
            continue
        kept.append(v)
    kept.append({"saved_at": now_str, "steps": steps, "verify_method": verify_method})
    kept = kept[-MAX_RECIPE_VARIANTS:]

    record = {
        "domain": domain,
        "start_url": start_url or existing.get("start_url", ""),
        "saved_at": now_str,
        "variants": kept,
        "steps": kept[-1]["steps"],
    }
    save_recipe(domain, record)
    return len(kept), is_new


def list_recipes():
    _ensure_dirs()
    out = []
    for f in sorted(RECIPES_DIR.glob("*.json")):
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
            vs = _extract_variants(r)
            if not vs:
                continue
            counts = [len(v["steps"]) for v in vs]
            step_txt = f"{min(counts)}–{max(counts)} steps" if min(counts) != max(counts) else f"{counts[0]} steps"
            flow_txt = f"{len(vs)} flow" + ("s" if len(vs) != 1 else "")
            out.append((r.get("domain", f.stem), f"{flow_txt}, {step_txt}"))
        except json.JSONDecodeError:
            continue
    return out


def delete_recipe(domain: str) -> bool:
    f = _domain_file(domain)
    if f.exists():
        f.unlink()
        return True
    return False


# ---------------------------------------------------------------- site guides

DEFAULT_GUIDES_FILE = BASE_DIR / "site_guides.json"


def _default_guides() -> dict:
    if DEFAULT_GUIDES_FILE.exists():
        try:
            return json.loads(DEFAULT_GUIDES_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def all_guides() -> dict:
    """Built-in guides shipped with the bot, overridden by the user's own."""
    merged = {k.lower(): v for k, v in _default_guides().items() if not k.startswith("_")}
    merged.update({k.lower(): v for k, v in (load().get("site_guides") or {}).items()})
    return merged


def guide_for(domain: str):
    domain = domain.lower()
    for d, text in all_guides().items():
        if domain == d or domain.endswith("." + d):
            return text
    return None


# ---------------------------------------------------------------- saved accounts

def add_account(record: dict) -> None:
    _ensure_dirs()
    with _lock:
        items = []
        if ACCOUNTS_FILE.exists():
            try:
                items = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                items = []
        items.append(record)
        ACCOUNTS_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def list_accounts() -> list[dict]:
    if not ACCOUNTS_FILE.exists():
        return []
    try:
        return json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []


# ---------------------------------------------------------------- proxy list helpers

def mark_dead(raws) -> None:
    data = load()
    dead = data.get("dead_proxies") or []
    for r in raws:
        if r in data["proxies"] and r not in dead:
            dead.append(r)
    data["dead_proxies"] = dead
    save(data)


def mark_alive(raw: str) -> None:
    data = load()
    if raw in (data.get("dead_proxies") or []):
        data["dead_proxies"].remove(raw)
        save(data)


def remove_proxies(raws) -> int:
    """Delete proxies by value, keeping the active one selected if it survives."""
    data = load()
    proxies = data["proxies"]
    idx = data.get("active_proxy")
    active = proxies[idx] if idx is not None and 0 <= idx < len(proxies) else None
    gone = list(raws)
    data["proxies"] = [p for p in proxies if p not in gone]
    data["dead_proxies"] = [p for p in (data.get("dead_proxies") or []) if p not in gone]
    data["proxy_cooldowns"] = {k: v for k, v in (data.get("proxy_cooldowns") or {}).items()
                               if k in data["proxies"]}
    data["proxy_fail_counts"] = {k: v for k, v in (data.get("proxy_fail_counts") or {}).items()
                                 if k in data["proxies"]}
    if active in data["proxies"]:
        data["active_proxy"] = data["proxies"].index(active)
    elif data["proxies"] and active is not None:
        # the selected proxy was removed: fall back to a remaining one, never silently to direct
        nxt = next_available_proxy_index(None, data)
        data["active_proxy"] = nxt if nxt is not None else 0
    else:
        data["active_proxy"] = None
    save(data)
    return len(proxies) - len(data["proxies"])

# ---------------------------------------------------------------- saved ID photos & 5-day cooldown

ID_PHOTO_COOLDOWN_SECONDS = 5 * 24 * 3600   # 5 days (ready again on day 6)


def _photo_id(entry_or_id) -> str:
    if isinstance(entry_or_id, dict):
        return str(entry_or_id.get("id") or "").strip()
    return str(entry_or_id or "").strip()


def id_photo_path(entry_or_id, data: dict | None = None) -> str | None:
    """Return full filesystem path for an ID photo entry or photo_id, if it exists."""
    if isinstance(entry_or_id, dict):
        fname = entry_or_id.get("file") or ""
        if fname:
            fp = ID_PHOTOS_DIR / fname
            if fp.exists() and fp.stat().st_size > 0:
                return str(fp)
    pid = _photo_id(entry_or_id)
    if not pid:
        return None
    data = load() if data is None else data
    for item in (data.get("id_photos") or []):
        if isinstance(item, dict) and _photo_id(item) == pid:
            fp = ID_PHOTOS_DIR / str(item.get("file") or "")
            if fp.exists() and fp.stat().st_size > 0:
                return str(fp)
    return None


def list_id_photos(data: dict | None = None) -> list[dict]:
    """Return all saved ID photos whose files exist on disk (auto-migrating legacy id_photo.jpg)."""
    _ensure_dirs()
    own_load = data is None
    data = load() if own_load else data
    photos = []
    for item in (data.get("id_photos") or []):
        if not isinstance(item, dict) or not item.get("id") or not item.get("file"):
            continue
        fp = ID_PHOTOS_DIR / str(item["file"])
        if fp.exists() and fp.stat().st_size > 0:
            photos.append(dict(item))
    # Auto-migrate single legacy data/id_photo.jpg into the backup pool
    if not photos and ID_PHOTO_FILE.exists() and ID_PHOTO_FILE.stat().st_size > 0:
        pid = f"p{int(time.time() * 1000)}"
        fname = f"{pid}.jpg"
        dst = ID_PHOTOS_DIR / fname
        dst.write_bytes(ID_PHOTO_FILE.read_bytes())
        entry = {"id": pid, "file": fname, "added_at": time.strftime("%Y-%m-%d %H:%M")}
        photos = [entry]
        if own_load:
            data["id_photos"] = photos
            data["active_id_photo"] = pid
            save(data)
    return photos


def add_id_photo(photo_bytes: bytes) -> tuple[dict, int]:
    """Save a new ID photo to the backup pool. Returns (entry, total_count)."""
    _ensure_dirs()
    data = load()
    photos = list_id_photos(data)
    pid = f"p{int(time.time() * 1000)}_{len(photos) + 1}"
    fname = f"{pid}.jpg"
    dst = ID_PHOTOS_DIR / fname
    with _lock:
        tmp = dst.with_suffix(".tmp")
        tmp.write_bytes(photo_bytes)
        tmp.replace(dst)
    entry = {"id": pid, "file": fname, "added_at": time.strftime("%Y-%m-%d %H:%M")}
    photos.append(entry)
    data["id_photos"] = photos
    if not data.get("active_id_photo"):
        data["active_id_photo"] = pid
    save(data)
    return entry, len(photos)


def save_id_photo(photo_bytes: bytes) -> str:
    """Backward-compatible helper: adds photo to pool and returns its path."""
    entry, _ = add_id_photo(photo_bytes)
    return str(ID_PHOTOS_DIR / entry["file"])


def remove_id_photo(index: int) -> bool:
    """Remove an ID photo by 0-based index, delete its file, and clean up its cooldown."""
    data = load()
    photos = list_id_photos(data)
    if index < 0 or index >= len(photos):
        return False
    removed = photos.pop(index)
    pid = _photo_id(removed)
    fp = ID_PHOTOS_DIR / str(removed.get("file") or "")
    try:
        if fp.exists():
            fp.unlink()
    except OSError:
        pass
    data["id_photos"] = photos
    cds = dict(data.get("id_photo_cooldowns") or {})
    cds.pop(pid, None)
    data["id_photo_cooldowns"] = cds
    if data.get("active_id_photo") == pid:
        nxt = get_available_id_photo(data=data)
        data["active_id_photo"] = nxt["id"] if nxt else (photos[0]["id"] if photos else "")
    save(data)
    return True


def id_photo_cooldown_remaining(entry_or_id, data: dict | None = None, now: float | None = None) -> int:
    """Seconds remaining in 5-day cooldown for an ID photo, or 0 if ready."""
    pid = _photo_id(entry_or_id)
    if not pid:
        return 0
    data = load() if data is None else data
    until = (data.get("id_photo_cooldowns") or {}).get(pid)
    if not until:
        return 0
    rem = int(until - (time.time() if now is None else now))
    return rem if rem > 0 else 0


def set_id_photo_cooldown(entry_or_id, seconds: int = ID_PHOTO_COOLDOWN_SECONDS) -> None:
    """Put an ID photo on 5-day cooldown while keeping it saved in the backup pool."""
    pid = _photo_id(entry_or_id)
    if not pid or seconds <= 0:
        return
    now = time.time()
    data = load()
    photos = list_id_photos(data)
    valid_ids = {_photo_id(x) for x in photos}
    cds = {k: ts for k, ts in (data.get("id_photo_cooldowns") or {}).items()
           if ts > now and k in valid_ids}
    if pid in valid_ids:
        cds[pid] = now + seconds
    data["id_photo_cooldowns"] = cds
    save(data)


def clear_id_photo_cooldown(entry_or_id) -> None:
    """Remove cooldown from a specific ID photo."""
    pid = _photo_id(entry_or_id)
    if not pid:
        return
    data = load()
    cds = dict(data.get("id_photo_cooldowns") or {})
    if pid in cds:
        cds.pop(pid, None)
        data["id_photo_cooldowns"] = cds
        save(data)


def clear_all_id_photo_cooldowns() -> int:
    """Clear cooldowns from all saved ID photos. Returns how many were cleared."""
    data = load()
    cds = data.get("id_photo_cooldowns") or {}
    count = len(cds)
    if count:
        data["id_photo_cooldowns"] = {}
        save(data)
    return count


def get_available_id_photo(exclude_ids=None, data: dict | None = None) -> dict | None:
    """Return the first saved ID photo not on cooldown (preferring active_id_photo if ready)."""
    data = load() if data is None else data
    photos = list_id_photos(data)
    if not photos:
        return None
    excl = {_photo_id(x) for x in (exclude_ids or ())}
    now = time.time()
    active_id = str(data.get("active_id_photo") or "")
    ordered = sorted(photos, key=lambda x: 0 if _photo_id(x) == active_id else 1)
    for item in ordered:
        pid = _photo_id(item)
        if pid in excl:
            continue
        if id_photo_cooldown_remaining(pid, data, now) == 0:
            return dict(item)
    return None


def next_backup_id_photo(failed_id: str, cooldown_seconds: int = ID_PHOTO_COOLDOWN_SECONDS,
                         exclude_ids=None) -> dict | None:
    """Put failed_id on 5-day cooldown (keeping it saved) and return the next ready backup ID photo."""
    fid = _photo_id(failed_id)
    if fid:
        set_id_photo_cooldown(fid, cooldown_seconds)
    excl = {_photo_id(x) for x in (exclude_ids or ())}
    if fid:
        excl.add(fid)
    nxt = get_available_id_photo(exclude_ids=excl)
    if nxt:
        set("active_id_photo", nxt["id"])
    return nxt


def get_id_photo_path() -> str | None:
    """Return path of the next ready (non-cooldown) ID photo, or None."""
    avail = get_available_id_photo()
    return id_photo_path(avail) if avail else None


def has_id_photo() -> bool:
    return bool(list_id_photos())


def delete_id_photo() -> bool:
    """Delete legacy single ID photo if present."""
    with _lock:
        if ID_PHOTO_FILE.exists():
            ID_PHOTO_FILE.unlink()
            return True
    return False


# ---------------------------------------------------------------- backup cards & 10-day cooldown

CARD_COOLDOWN_SECONDS = 10 * 24 * 3600   # 10 days


def card_key(card_or_num) -> str:
    """Normalized digits-only identifier for a credit card."""
    raw = card_or_num.get("card_number", "") if isinstance(card_or_num, dict) else str(card_or_num or "")
    return re.sub(r"\D", "", str(raw))


def _norm_card(card: dict) -> dict:
    num = card_key(card)
    out = {}
    if num:
        out["card_number"] = num
    for k in ("card_expiry", "card_cvv", "zip_code"):
        v = str(card.get(k) or "").strip()
        if v:
            out[k] = v
    return out


def list_cards(data: dict | None = None) -> list[dict]:
    """Return all saved cards (auto-including legacy last_card if cards list is empty)."""
    data = load() if data is None else data
    cards = [c for c in (data.get("cards") or []) if isinstance(c, dict) and card_key(c)]
    if not cards:
        last = data.get("last_card") or {}
        if isinstance(last, dict) and card_key(last):
            cards = [_norm_card(last)]
    return cards


def add_card(card: dict) -> tuple[bool, int]:
    """Add or update a card in the saved cards list. Returns (is_new, total_cards)."""
    norm = _norm_card(card)
    k = card_key(norm)
    if not k:
        return False, len(list_cards())
    data = load()
    cards = list_cards(data)
    is_new = True
    for idx, existing in enumerate(cards):
        if card_key(existing) == k:
            cards[idx] = {**existing, **norm}
            is_new = False
            break
    if is_new:
        cards.append(norm)
    data["cards"] = cards
    if not card_key(data.get("last_card") or {}) or card_key(data.get("last_card") or {}) == k:
        data["last_card"] = norm
    save(data)
    return is_new, len(cards)


def remove_card(index: int) -> bool:
    """Remove a card by 0-based index from saved cards and clean up its cooldown."""
    data = load()
    cards = list_cards(data)
    if index < 0 or index >= len(cards):
        return False
    removed = cards.pop(index)
    rk = card_key(removed)
    data["cards"] = cards
    cds = dict(data.get("card_cooldowns") or {})
    cds.pop(rk, None)
    data["card_cooldowns"] = cds
    if card_key(data.get("last_card") or {}) == rk:
        nxt = get_available_card(data=data)
        data["last_card"] = nxt if nxt else (cards[0] if cards else {})
    save(data)
    return True


def card_cooldown_remaining(card_or_num, data: dict | None = None, now: float | None = None) -> int:
    """Seconds remaining in 10-day cooldown for a card, or 0 if ready."""
    k = card_key(card_or_num)
    if not k:
        return 0
    data = load() if data is None else data
    until = (data.get("card_cooldowns") or {}).get(k)
    if not until:
        return 0
    rem = int(until - (time.time() if now is None else now))
    return rem if rem > 0 else 0


def set_card_cooldown(card_or_num, seconds: int = CARD_COOLDOWN_SECONDS) -> None:
    """Put a card on cooldown (default 10 days) while keeping it saved in the card pool."""
    k = card_key(card_or_num)
    if not k or seconds <= 0:
        return
    now = time.time()
    data = load()
    cards = list_cards(data)
    # Keep failed card saved in cards list so it stays as a backup after cooldown expires
    if isinstance(card_or_num, dict) and not any(card_key(c) == k for c in cards):
        cards.append(_norm_card(card_or_num))
    data["cards"] = cards
    valid_keys = {card_key(c) for c in cards}
    cds = {ck: ts for ck, ts in (data.get("card_cooldowns") or {}).items()
           if ts > now and ck in valid_keys}
    cds[k] = now + seconds
    data["card_cooldowns"] = cds
    save(data)


def clear_card_cooldown(card_or_num) -> None:
    """Remove cooldown from a card."""
    k = card_key(card_or_num)
    if not k:
        return
    data = load()
    cds = dict(data.get("card_cooldowns") or {})
    if k in cds:
        cds.pop(k, None)
        data["card_cooldowns"] = cds
        save(data)


def clear_all_card_cooldowns() -> int:
    """Clear cooldowns from all saved cards. Returns how many were cleared."""
    data = load()
    cds = data.get("card_cooldowns") or {}
    count = len(cds)
    if count:
        data["card_cooldowns"] = {}
        save(data)
    return count


def get_available_card(exclude_keys=None, data: dict | None = None) -> dict | None:
    """Return the first saved card not on cooldown (preferring last_card if it is ready)."""
    data = load() if data is None else data
    cards = list_cards(data)
    if not cards:
        return None
    excl = {card_key(x) for x in (exclude_keys or ())}
    now = time.time()
    last_k = card_key(data.get("last_card") or {})
    # Prefer the currently selected/last card if it's ready and not excluded
    ordered = sorted(cards, key=lambda c: 0 if card_key(c) == last_k else 1)
    for c in ordered:
        ck = card_key(c)
        if ck in excl:
            continue
        if card_cooldown_remaining(ck, data, now) == 0:
            return dict(c)
    return None


def next_backup_card(failed_card: dict, cooldown_seconds: int = CARD_COOLDOWN_SECONDS,
                     exclude_keys=None) -> dict | None:
    """Put failed_card on 10-day cooldown (keeping it saved) and return the next ready backup card."""
    fk = card_key(failed_card)
    if fk:
        set_card_cooldown(failed_card, cooldown_seconds)
    excl = {card_key(x) for x in (exclude_keys or ())}
    if fk:
        excl.add(fk)
    nxt = get_available_card(exclude_keys=excl)
    if nxt:
        set("last_card", nxt)
    return nxt

# ---------------------------------------------------------------- backup emails pool

_EMAIL_EXTRACT_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def extract_emails(text: str) -> list[str]:
    """Extract unique email addresses from plain text or file content, preserving order."""
    seen = {}
    out: list[str] = []
    for raw in _EMAIL_EXTRACT_RE.findall(str(text or "")):
        e = raw.strip()
        low = e.lower()
        if low not in seen:
            seen[low] = True
            out.append(e)
    return out


def load_emails() -> list[dict]:
    _ensure_dirs()
    with _lock:
        if EMAILS_FILE.exists():
            try:
                raw = json.loads(EMAILS_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    return [x for x in raw if isinstance(x, dict) and x.get("email")]
            except json.JSONDecodeError:
                pass
    return []


def save_emails(items: list[dict]) -> None:
    _ensure_dirs()
    with _lock:
        tmp = EMAILS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(EMAILS_FILE)


def add_emails(emails: list[str]) -> tuple[int, int]:
    """Add new unique emails to the backup pool. Returns (added_count, unused_count)."""
    items = load_emails()
    existing = {str(x["email"]).strip().lower() for x in items}
    added = 0
    now_str = time.strftime("%Y-%m-%d %H:%M")
    for raw in emails:
        e = str(raw or "").strip()
        low = e.lower()
        if not e or low in existing:
            continue
        existing.add(low)
        items.append({"email": e, "status": "unused", "result": "", "added_at": now_str, "used_at": ""})
        added += 1
    if added:
        save_emails(items)
    unused = sum(1 for x in items if x.get("status") == "unused")
    return added, unused


def remove_emails(emails: list[str]) -> tuple[int, int]:
    """Remove matching emails from the backup pool. Returns (removed_count, unused_count)."""
    targets = {str(e or "").strip().lower() for e in emails if str(e or "").strip()}
    if not targets:
        items = load_emails()
        return 0, sum(1 for x in items if x.get("status") == "unused")
    items = load_emails()
    kept = [x for x in items if str(x["email"]).strip().lower() not in targets]
    removed = len(items) - len(kept)
    if removed:
        save_emails(kept)
    unused = sum(1 for x in kept if x.get("status") == "unused")
    return removed, unused


def clear_unused_emails() -> int:
    """Delete all unused emails from the pool (keeping used history for export)."""
    items = load_emails()
    kept = [x for x in items if x.get("status") != "unused"]
    removed = len(items) - len(kept)
    if removed:
        save_emails(kept)
    return removed


def email_stats() -> dict:
    items = load_emails()
    unused = sum(1 for x in items if x.get("status") == "unused")
    completed = sum(1 for x in items if x.get("status") == "used" and x.get("result") == "completed")
    incomplete = sum(1 for x in items if x.get("status") == "used" and x.get("result") == "incomplete")
    in_progress = sum(1 for x in items if x.get("status") == "used" and x.get("result") == "in_progress")
    return {
        "total": len(items),
        "unused": unused,
        "used": len(items) - unused,
        "completed": completed,
        "incomplete": incomplete,
        "in_progress": in_progress,
    }


def upcoming_emails(limit: int = 3, current_email: str | None = None) -> list[tuple[str, str]]:
    """Return up to `limit` emails showing current/next queue (never dumping the full list)."""
    items = load_emails()
    out: list[tuple[str, str]] = []
    cur_low = (current_email or "").strip().lower()
    if cur_low:
        out.append((current_email.strip(), "🔄 Using now"))
    for x in items:
        if len(out) >= limit:
            break
        if x.get("status") != "unused":
            continue
        em = str(x["email"]).strip()
        if em.lower() == cur_low:
            continue
        badge = "▶️ Next" if len(out) == 0 else "⏭ Upcoming"
        out.append((em, badge))
    return out


def pop_next_email() -> tuple[str | None, int]:
    """Claim the next unused email (marked used immediately so it is never reused).

    Returns (email_or_None, remaining_unused_count).
    """
    items = load_emails()
    chosen = None
    for x in items:
        if x.get("status") == "unused":
            x["status"] = "used"
            x["result"] = "in_progress"
            x["used_at"] = time.strftime("%Y-%m-%d %H:%M")
            chosen = str(x["email"]).strip()
            break
    if chosen is not None:
        save_emails(items)
    rem = sum(1 for x in items if x.get("status") == "unused")
    return chosen, rem


def mark_email_result(email: str, completed: bool) -> None:
    """Update a used pool email's final result to 'completed' or 'incomplete'."""
    target = str(email or "").strip().lower()
    if not target:
        return
    items = load_emails()
    changed = False
    for x in items:
        if str(x["email"]).strip().lower() == target:
            x["status"] = "used"
            x["result"] = "completed" if completed else "incomplete"
            if not x.get("used_at"):
                x["used_at"] = time.strftime("%Y-%m-%d %H:%M")
            changed = True
            break
    if changed:
        save_emails(items)


def format_emails_export() -> str:
    """Format all pool emails for .txt download with | Used | Completed / Incomplete markers."""
    items = load_emails()
    lines = []
    for x in items:
        em = str(x["email"]).strip()
        if x.get("status") != "used":
            lines.append(em)
        else:
            res = x.get("result") or ""
            if res == "completed":
                lines.append(f"{em} | Used | Completed")
            elif res == "incomplete":
                lines.append(f"{em} | Used | Incomplete")
            else:
                lines.append(f"{em} | Used | In Progress")
    return "\n".join(lines) + ("\n" if lines else "")
