"""Everything that touches Chromium through Playwright.

Each sign up gets a brand new browser with an empty profile (no cookies,
no history, no saved logins), optionally behind a proxy, and it is closed
when the job ends.
"""
import asyncio
import re
import sys
from urllib.parse import urlsplit

from playwright.async_api import Browser, Page, Playwright

VIEWPORT = {"width": 1280, "height": 900}
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------- proxies

def parse_proxy(raw: str) -> dict:
    """Accepts scheme://user:pass@host:port, host:port, or host:port:user:pass."""
    raw = raw.strip()
    if not raw:
        raise ValueError("Empty proxy")
    if "://" not in raw:
        parts = raw.split(":")
        if len(parts) == 2:
            raw = f"http://{parts[0]}:{parts[1]}"
        elif len(parts) == 4:
            raw = f"http://{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}"
        else:
            raise ValueError("Unrecognized format")
    u = urlsplit(raw)
    if u.scheme not in ("http", "https", "socks5", "socks4"):
        raise ValueError("Only http, https, socks5 and socks4 are supported")
    if not u.hostname or not u.port:
        raise ValueError("Both host and port are required")
    proxy = {"server": f"{u.scheme}://{u.hostname}:{u.port}"}
    if u.username:
        if u.scheme.startswith("socks"):
            raise ValueError("Chrome does not support SOCKS proxies with a username/password. Use an HTTP proxy instead")
        proxy["username"] = u.username
        proxy["password"] = u.password or ""
    return proxy


def mask_proxy(raw: str) -> str:
    try:
        p = parse_proxy(raw)
    except ValueError:
        return raw
    user = f"{p['username']}:****@" if p.get("username") else ""
    scheme, hostport = p["server"].split("://", 1)
    return f"{scheme}://{user}{hostport}"


# ---------------------------------------------------------------- launch

async def launch(pw: Playwright, proxy: dict | None, headless: bool = True) -> Browser:
    args = [
        "--disable-blink-features=AutomationControlled",
        "--no-first-run",
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-sync",
        "--disable-default-apps",
        "--mute-audio",
    ]
    if sys.platform.startswith("linux"):
        # Essential & much faster inside Termux proot-distro Ubuntu (ARM64)
        args.extend([
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-software-rasterizer",
            "--renderer-process-limit=2",
        ])
    if proxy:
        # Prevent WebRTC and local DNS leaks outside the proxy.
        args.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
        proxy_host = urlsplit(proxy.get("server", "")).hostname
        if proxy_host:
            args.append(f"--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE {proxy_host}")
    kwargs = {
        "headless": headless,
        "args": args,
    }
    if proxy:
        kwargs["proxy"] = proxy
    return await pw.chromium.launch(**kwargs)


async def _abort_heavy_assets(route):
    if route.request.resource_type in ("media", "font"):
        await route.abort()
    else:
        await route.continue_()


async def new_page(browser: Browser, timezone_id: str | None = None) -> Page:
    ctx_kwargs = {
        "viewport": VIEWPORT,
        "user_agent": USER_AGENT,
        "locale": "en-US",
        "reduced_motion": "reduce",
    }
    if timezone_id:
        ctx_kwargs["timezone_id"] = timezone_id
    try:
        ctx = await browser.new_context(**ctx_kwargs)
    except Exception:  # noqa: BLE001 - fall back if a timezone ID is unrecognized
        ctx_kwargs.pop("timezone_id", None)
        ctx = await browser.new_context(**ctx_kwargs)
    page = await ctx.new_page()
    page.set_default_timeout(30000 if sys.platform.startswith("linux") else 15000)
    try:
        # Only intercept heavy font/media URLs instead of every single request (much faster!)
        await page.route(re.compile(r"\.(woff2?|ttf|otf|eot|mp4|webm|mp3|wav|avi|mov)(\?.*)?$", re.I), lambda r: r.abort())
    except Exception:  # noqa: BLE001
        pass
    return page


IP_SERVICES = ("https://ipinfo.io/json", "http://ip-api.com/json",
               "https://api.ipify.org?format=json", "http://api.ipify.org?format=json")


async def check_ip(pw: Playwright, proxy: dict | None, headless: bool = True,
                   services=IP_SERVICES, timeout_ms: int = 15000) -> dict:
    """Which IP do websites see through this proxy? Lightweight: no browser window is opened."""
    ctx = await pw.request.new_context(proxy=proxy, ignore_https_errors=True,
                                       extra_http_headers={"User-Agent": USER_AGENT})
    try:
        for url in services:
            try:
                resp = await ctx.get(url, timeout=timeout_ms)
                if not resp.ok:
                    continue
                info = await resp.json()
                if "query" in info:   # ip-api.com field names
                    info = {"ip": info.get("query"), "city": info.get("city"),
                            "region": info.get("regionName"), "country": info.get("country"),
                            "org": info.get("isp"), "timezone": info.get("timezone")}
                return info
            except Exception:  # noqa: BLE001 - try the next service
                continue
        raise RuntimeError("No connection through this proxy (all IP lookup services failed). "
                           "The proxy may be offline, blocked, or the login details may be wrong")
    finally:
        await ctx.dispose()


async def check_many(pw: Playwright, raws: list[str], concurrency: int = 6) -> dict:
    """Test many proxies at once. Returns {raw: info dict or error string}."""
    sem = asyncio.Semaphore(concurrency)
    out = {}

    async def one(raw):
        async with sem:
            try:
                out[raw] = await check_ip(pw, parse_proxy(raw))
            except Exception as e:  # noqa: BLE001
                out[raw] = str(e).splitlines()[0][:120]

    await asyncio.gather(*(one(r) for r in raws))
    return out


# ---------------------------------------------------------------- page snapshot

_SNAPSHOT_JS = r"""
() => {
  document.querySelectorAll('[data-agent-id]').forEach(e => e.removeAttribute('data-agent-id'));
  const sel = 'input,textarea,select,button,a[href],[role=button],[role=link],[role=checkbox],' +
              '[role=tab],[role=option],[role=menuitem],[role=combobox],[contenteditable=true],label,summary';
  const out = [];
  let n = 0;
  let fileIdx = 0;
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    return r.width > 1 && r.height > 1 && st.visibility !== 'hidden' && st.display !== 'none';
  };
  for (const el of document.querySelectorAll(sel)) {
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'input' && type === 'hidden') continue;
    const isFile = (tag === 'input' && type === 'file');
    let thisFileIdx = -1;
    if (isFile) {
      thisFileIdx = fileIdx++;
    }
    if (tag === 'label') {
      const c = el.control;
      if (!c || !['checkbox', 'radio', 'file'].includes(c.type)) continue;
    }
    if (!isFile && !vis(el)) continue;
    const r = el.getBoundingClientRect();
    if (!isFile && (r.bottom < -50 || r.top > window.innerHeight * 2.5)) continue;
    n += 1;
    if (n > 160) break;
    el.setAttribute('data-agent-id', String(n));
    let label = '';
    if (el.id) {
      const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (l) label = l.innerText.trim().replace(/\s+/g, ' ').slice(0, 60);
    }
    if (!label && isFile && el.parentElement) {
      label = (el.parentElement.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 60);
    }
    const isField = ['input', 'textarea', 'select'].includes(tag);
    let text = isField ? '' : (el.innerText || el.getAttribute('value') || '').trim().replace(/\s+/g, ' ').slice(0, 80);
    let value = '';
    if (isField && !['checkbox', 'radio', 'submit', 'button'].includes(type)) value = type === 'password' ? (el.value ? '***' : '') : (el.value || '').slice(0, 40);
    out.push({
      id: n, tag, type,
      name: el.getAttribute('name') || '',
      elid: el.id || '',
      placeholder: el.getAttribute('placeholder') || '',
      aria: el.getAttribute('aria-label') || '',
      role: el.getAttribute('role') || '',
      autocomplete: el.getAttribute('autocomplete') || '',
      maxlength: el.getAttribute('maxlength') || '',
      label, text, value,
      options: tag === 'select' ? [...el.options].slice(0, 40).map(o => o.text.trim()).filter(Boolean).join('|').slice(0, 220) : '',
      expanded: el.getAttribute('aria-expanded') || '',
      required: el.required === true || el.getAttribute('aria-required') === 'true',
      checked: el.checked === true,
      disabled: !!el.disabled,
      in_view: isFile ? true : (r.top >= 0 && r.bottom <= window.innerHeight),
      file_index: thisFileIdx,
      pos: (!isFile && !text && !label && !el.getAttribute('aria-label') && !el.getAttribute('placeholder'))
        ? ((r.top > window.innerHeight * 0.65 ? 'bottom-' : (r.top < window.innerHeight * 0.35 ? 'top-' : 'mid-'))
           + (r.left < window.innerWidth * 0.25 ? 'left' : (r.left > window.innerWidth * 0.75 ? 'right' : 'center')))
        : '',
    });
  }
  const bodyText = (document.body ? document.body.innerText : '').replace(/\s+\n/g, '\n').slice(0, 1800);
  return {elements: out, text: bodyText};
}
"""


async def snapshot(page: Page) -> dict:
    try:
        snap = await page.evaluate(_SNAPSHOT_JS)
    except Exception:  # noqa: BLE001 - page may be mid-navigation
        await asyncio.sleep(0.8)
        snap = await page.evaluate(_SNAPSHOT_JS)
    snap["url"] = page.url
    try:
        snap["title"] = await page.title()
    except Exception:  # noqa: BLE001
        snap["title"] = ""
    return snap


def element_line(e: dict) -> str:
    bits = [f"[{e['id']}] <{e['tag']}"]
    if e["type"]:
        bits.append(f" type={e['type']}")
    if e["role"]:
        bits.append(f" role={e['role']}")
    bits.append(">")
    for key in ("name", "placeholder", "aria", "label", "autocomplete"):
        if e.get(key):
            bits.append(f' {key}="{e[key]}"')
    if e.get("maxlength"):
        bits.append(f" maxlength={e['maxlength']}")
    if e.get("text"):
        bits.append(f' text="{e["text"]}"')
    if e.get("value"):
        bits.append(f' value="{e["value"]}"')
    if e.get("pos"):
        bits.append(f' pos="{e["pos"]}"')
    if e.get("options"):
        bits.append(f' options="{e["options"]}"')
    if e.get("expanded"):
        bits.append(f" expanded={e['expanded']}")
    if e.get("required"):
        bits.append(" REQUIRED")
    if e.get("checked"):
        bits.append(" CHECKED")
    if e.get("disabled"):
        bits.append(" DISABLED")
    if not e.get("in_view"):
        bits.append(" (below, scroll)")
    return "".join(bits)


# ---------------------------------------------------------------- stable locators for recipes

_GENERATED_ID = re.compile(r"(\d{3,}|:|^[a-f0-9]{8,}$|^radix|^headlessui|^react|^mui)", re.I)


def locator_spec(e: dict) -> dict:
    """A description that can find the same element on a later visit."""
    tag = e["tag"]
    if e.get("elid") and not _GENERATED_ID.search(e["elid"]) and len(e["elid"]) < 40:
        return {"css": f'[id="{e["elid"]}"]'}
    if e.get("name") and tag in ("input", "textarea", "select", "button"):
        return {"css": f'{tag}[name="{e["name"]}"]'}
    if e.get("placeholder"):
        return {"css": f'{tag}[placeholder="{e["placeholder"]}"]'}
    if e.get("aria"):
        return {"css": f'{tag}[aria-label="{e["aria"]}"]'}
    if tag == "input" and e.get("type") == "file":
        idx = int(e.get("file_index", 0) or 0)
        return {"css": 'input[type="file"]', "nth": max(0, idx)}
    if tag == "input" and e.get("type") in ("email", "password", "tel"):
        return {"css": f'input[type="{e["type"]}"]'}
    if tag == "input" and e.get("autocomplete") == "one-time-code":
        return {"css": 'input[autocomplete="one-time-code"]'}
    if e.get("text"):
        return {"tag": tag, "text": e["text"]}
    return {"css": tag}


async def resolve(page: Page, spec: dict, timeout: int | None = None, *, attached_ok: bool = False):
    if timeout is None:
        timeout = 20000 if sys.platform.startswith("linux") else 12000
    nth = spec.get("nth")
    if "css" in spec:
        base = page.locator(spec["css"])
    else:
        base = page.locator(spec["tag"]).filter(
            has_text=re.compile(rf"^\s*{re.escape(spec['text'])}\s*$")
        )
    loc = base.nth(int(nth)) if nth is not None else base.first
    is_file_css = 'type="file"' in str(spec.get("css") or "")
    state = "attached" if (attached_ok or is_file_css) else "visible"
    await loc.wait_for(state=state, timeout=timeout)
    return loc


def by_agent_id(page: Page, agent_id):
    return page.locator(f'[data-agent-id="{int(agent_id)}"]').first


# ---------------------------------------------------------------- actions

async def open_url(page: Page, url: str):
    """Open a URL without waiting for every slow script/ad on heavy sites.

    Only fails if the site sends nothing at all within 60 seconds.
    """
    try:
        await page.goto(url, wait_until="commit", timeout=40000)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(
            "The site did not respond within 40 seconds. Check the link, your internet connection and the proxy."
        ) from e
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=10000)
    except Exception:  # noqa: BLE001 - slow page: carry on with what has loaded
        pass
    await asyncio.sleep(1.0)


async def settle(page: Page, quick: bool = False):
    if quick:
        await asyncio.sleep(0.15)
        return
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=10000)
    except Exception:  # noqa: BLE001
        pass
    await asyncio.sleep(1.5)


MONTHS = ["january", "february", "march", "april", "may", "june", "july",
          "august", "september", "october", "november", "december"]


def _best_option(options: list[dict], wanted: str):
    """Pick the <select> option that matches wanted ("August", "Aug", "08", "8", "1998"...)."""
    w = wanted.strip().lower()
    if not w:
        return None
    texts = [(o, o["t"].strip().lower(), str(o["v"]).strip().lower()) for o in options]
    for o, t, v in texts:
        if w in (t, v):
            return o
    if w.isdigit():
        n = int(w)
        for o, t, v in texts:
            if (t.isdigit() and int(t) == n) or (v.isdigit() and int(v) == n):
                return o
        if 1 <= n <= 12:   # month number but the list shows month names
            name = MONTHS[n - 1]
            for o, t, _ in texts:
                if t in (name, name[:3]) or t.startswith(name[:3]):
                    return o
    for o, t, _ in texts:
        if len(w) >= 3 and (t.startswith(w) or w.startswith(t[:3]) and len(t) >= 3 and t[:3] == w[:3]):
            return o
    for o, t, _ in texts:
        if len(w) >= 3 and w in t:
            return o
    return None


async def _js_click(loc):
    await loc.evaluate("e => { e.scrollIntoView({block: 'center'}); e.click(); }")


async def smart_click(page: Page, loc):
    try:
        await loc.scroll_into_view_if_needed(timeout=4000)
    except Exception:  # noqa: BLE001
        pass
    click_ms = 12000 if sys.platform.startswith("linux") else 6000
    try:
        await loc.click(timeout=click_ms)
        return
    except Exception:  # noqa: BLE001 - overlay, animation, zero size
        pass
    try:
        await loc.click(timeout=5000, force=True)
        return
    except Exception:  # noqa: BLE001
        pass
    await _js_click(loc)


async def smart_fill(page: Page, loc, value: str):
    """Fill and make sure the value really stuck (React/Vue inputs sometimes ignore fill)."""
    try:
        await loc.scroll_into_view_if_needed(timeout=4000)
    except Exception:  # noqa: BLE001
        pass
    try:
        await loc.fill(value, timeout=6000)
    except Exception:  # noqa: BLE001 - custom widget
        pass
    try:
        actual = await loc.input_value(timeout=2000)
    except Exception:  # noqa: BLE001 - not a real input (contenteditable etc.)
        actual = None
    if actual != value:
        await smart_click(page, loc)
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Backspace")
        await page.keyboard.type(value, delay=15)
    # let frameworks run their validation
    try:
        await loc.evaluate("e => { e.dispatchEvent(new Event('change', {bubbles: true})); e.blur && e.blur(); }")
    except Exception:  # noqa: BLE001
        pass


async def smart_select(page: Page, loc, value: str):
    """Native <select> or a custom dropdown (button/div/input that opens a list)."""
    tag = await loc.evaluate("e => e.tagName.toLowerCase()")
    if tag == "select":
        options = await loc.evaluate("e => [...e.options].map(o => ({v: o.value, t: o.text}))")
        best = _best_option(options, value)
        if not best:
            shown = ", ".join(o["t"].strip() for o in options[:15])
            raise ValueError(f"no option matching '{value}'. Options: {shown}")
        await loc.select_option(value=best["v"], timeout=6000)
        return
    # custom dropdown: open it, then click the matching option
    await smart_click(page, loc)
    await asyncio.sleep(0.3)
    if tag == "input":
        try:
            await page.keyboard.type(value, delay=20)
            await asyncio.sleep(0.4)
        except Exception:  # noqa: BLE001
            pass
    exact = re.compile(rf"^\s*{re.escape(value)}\s*$", re.I)
    candidates = page.locator(
        "[role=option], [role=menuitem], [role=listbox] li, ul li, [class*=option], [class*=Option], [class*=item]"
    ).filter(has_text=exact)
    count = await candidates.count()
    for i in range(count):
        c = candidates.nth(i)
        if await c.is_visible():
            await smart_click(page, c)
            return
    if tag == "input":
        await page.keyboard.press("Enter")
        return
    raise ValueError(f"opened the dropdown but found no visible option '{value}'")


async def smart_upload(page: Page, loc, file_path: str):
    """Upload a local image/file via <input type=file> or a visible upload button/dropzone."""
    if not file_path:
        raise ValueError("No ID photo file path provided")
    tag = ""
    inp_type = ""
    try:
        info = await loc.evaluate("e => ({tag: e.tagName.toLowerCase(), type: (e.getAttribute('type') || '').toLowerCase()})")
        tag, inp_type = info.get("tag", ""), info.get("type", "")
    except Exception:  # noqa: BLE001
        pass
    # Case 1: locator is already an <input type="file">
    if tag == "input" and inp_type == "file":
        await loc.set_input_files(file_path, timeout=10000)
        await asyncio.sleep(0.8)
        return
    # Case 2: locator wraps an <input type="file"> (common in dropzones/labels)
    try:
        nested = loc.locator('input[type="file"]').first
        if await nested.count() > 0:
            await nested.set_input_files(file_path, timeout=10000)
            await asyncio.sleep(0.8)
            return
    except Exception:  # noqa: BLE001
        pass
    # Case 3: clicking the button triggers the native file chooser
    try:
        async with page.expect_file_chooser(timeout=6000) as fc_info:
            await smart_click(page, loc)
        fc = await fc_info.value
        await fc.set_files(file_path)
        await asyncio.sleep(0.8)
        return
    except Exception:  # noqa: BLE001
        pass
    # Case 4: fallback — find the first empty <input type="file"> on the page
    file_inputs = page.locator('input[type="file"]')
    cnt = await file_inputs.count()
    for idx in range(cnt):
        fi = file_inputs.nth(idx)
        try:
            has_files = await fi.evaluate("e => !!(e.files && e.files.length > 0)")
            if not has_files:
                await fi.set_input_files(file_path, timeout=10000)
                await asyncio.sleep(0.8)
                return
        except Exception:  # noqa: BLE001
            continue
    if cnt > 0:
        await file_inputs.first.set_input_files(file_path, timeout=10000)
        await asyncio.sleep(0.8)
        return
    raise RuntimeError("Could not upload photo: no file chooser or file input was found")


async def do_action(page: Page, action: str, loc=None, value: str = "", seconds: float = 0):
    """Run one action. loc is a Playwright locator for element actions."""
    if action == "click":
        await smart_click(page, loc)
    elif action == "fill":
        await smart_fill(page, loc, value)
    elif action == "type":
        # Click then type key by key: works for OTP boxes that jump forward.
        await smart_click(page, loc)
        await page.keyboard.type(value, delay=45)
    elif action == "select":
        await smart_select(page, loc, value)
    elif action == "upload":
        await smart_upload(page, loc, value)
    elif action == "check":
        try:
            if not await loc.is_checked():
                await loc.check(timeout=5000)
        except Exception:  # noqa: BLE001 - styled checkbox
            await smart_click(page, loc)
    elif action == "press":
        await page.keyboard.press(value or "Enter")
    elif action == "scroll":
        await page.mouse.wheel(0, 700)
    elif action == "goto":
        await open_url(page, value)
    elif action == "wait":
        await asyncio.sleep(max(1.0, min(float(seconds or 3), 90.0)))
        return
    else:
        raise ValueError(f"unknown action {action}")
    await settle(page, quick=action in ("fill", "type", "select", "check"))


async def page_signature(page: Page) -> str:
    try:
        return page.url + "|" + await page.evaluate(
            "() => (document.body ? document.body.innerText : '').slice(0, 4000)")
    except Exception:  # noqa: BLE001
        return page.url
