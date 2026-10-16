#!/usr/bin/env python3
"""
FirstCry PRIORITY stock tracker
===============================
Watches ONLY the links in PRODUCTS (delivery pincode 600075). One pass per run,
built for a GitHub Actions schedule.

  * Product in stock  -> ONE loud Telegram alert, then that product is left
                         alone for COOLDOWN_MINUTES. After that it is tracked
                         again (and alerts again if it is still in stock).
  * Nothing else is sent: no baseline message, no digest, no daily summary.
    (The one exception is a throttled "I can't read the pages" warning, so a
    silent failure can't make you miss a drop.)

    python scraper.py               normal single pass
    python scraper.py --debug       same, plus a screenshot of every product
    python scraper.py --test-alert  send a sample alert (no scraping) and exit
"""

import argparse
import asyncio
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from playwright.async_api import async_playwright

# ============================================================
# CONFIG  -  the only part you normally edit
# ============================================================

PINCODE = "600075"
COOLDOWN_MINUTES = 30

# (label, link). Leave the label "" to use the name found on the page.
PRODUCTS = [
    ("Hot Wheels Ferrari LaFerrari - Yellow",
     "https://fclinks.firstcry.com/obZe/y31mm8jm"),
    ("Hot Wheels Ferrari LaFerrari 5/5 Die-cast Model Car - Yellow",
     "https://fclinks.firstcry.com/obZe/yqtc8d5t"),
    ("Hot Wheels Pantone 175 67 Ford Bronco Die-cast Free Wheel Toy Car - Deep Brown",
     "https://fclinks.firstcry.com/obZe/wgq5md84"),
    ("Hot Wheels 1/5 Silver Series Vintage Club Lamborghini Countach LP 500 Qv Die-cast Car - White",
     "https://fclinks.firstcry.com/obZe/63wvfvy0"),
    ("Hot Wheels 84 Audi Sport Quattro - Red",
     "https://fclinks.firstcry.com/obZe/ad1k686e"),
    ("Hot Wheels Premium Fast & Furious Die-Cast Toy Car for Adult Collectors - Orange",
     "https://fclinks.firstcry.com/obZe/gzufznpb"),
    ("", "https://fclinks.firstcry.com/obZe/h6bdvv87"),
    ("", "https://fclinks.firstcry.com/obZe/lvof3x6r"),
    ("", "https://fclinks.firstcry.com/obZe/od6gc4ck"),
    ("", "https://fclinks.firstcry.com/obZe/03zdz6pz"),
    ("", "https://fclinks.firstcry.com/obZe/ubjqwv33"),
    ("", "https://fclinks.firstcry.com/obZe/0p4etvtb"),
]

STATE_FILE = "priority_state.json"
DEBUG_DIR = "debug"

# Timing. Kept tight so a normal run finishes well inside one billed Actions minute.
PAGE_TIMEOUT_MS = 20_000      # max time for a page to start loading
READ_TIMEOUT_S = 12           # max time to wait for the page to show its buttons
CONCURRENCY = 5               # product pages opened at the same time
RUN_DEADLINE_S = 75           # hard stop for the whole scan
HEALTH_ALERT_EVERY_HOURS = 6  # "can't read pages" warning is throttled to this
HEARTBEAT_EVERY_DAYS = 25     # tiny commit so GitHub never pauses the schedule (60-day rule)
MAX_FAILURE_SNAPSHOTS = 1     # screenshots per run when something is unreadable

IST = timezone(timedelta(hours=5, minutes=30))
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

COOLDOWN = timedelta(minutes=COOLDOWN_MINUTES)

BLOCK_RE = re.compile(
    r"access denied|captcha|attention required|just a moment|are you a robot|"
    r"robot or human|pardon our interruption|request blocked|unusual traffic",
    re.I,
)

# ============================================================
# SMALL HELPERS
# ============================================================


def utcnow():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.isoformat(timespec="seconds")


def parse_iso(value):
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def key_of(url):
    """Stable id for a product = last part of its short link."""
    return url.rstrip("/").rsplit("/", 1)[-1]


@dataclass
class Result:
    status: str = "UNKNOWN"  # IN_STOCK | OUT_OF_STOCK | UNKNOWN
    reason: str = ""
    title: str = ""
    price: str = ""
    pin_ok: bool = False
    direct_url: str = ""
    buy: list = field(default_factory=list)
    oos: list = field(default_factory=list)


# ============================================================
# STATE  (tiny JSON file committed back to the repo, only when it changes)
# ============================================================


def load_state():
    state = {"notified": {}, "heartbeat": None, "last_health_alert": None}
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            for k in state:
                if k in loaded:
                    state[k] = loaded[k]
    except FileNotFoundError:
        pass
    except Exception as e:  # corrupt file -> start clean rather than crash
        print(f"State file unreadable ({e}); starting fresh")
    if not isinstance(state["notified"], dict):
        state["notified"] = {}
    return state


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    os.replace(tmp, STATE_FILE)


# ============================================================
# TELEGRAM
# ============================================================


def _tg(method, payload):
    """POST to the Bot API with retries. Returns True on success. Never logs the token."""
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        print("Telegram not configured (TELEGRAM_TOKEN / TELEGRAM_CHAT_ID missing)")
        return False

    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )

    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return bool(json.load(resp).get("ok"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            print(f"Telegram HTTP {e.code}: {body[:200]}")
            if e.code == 429:
                try:
                    wait = int(json.loads(body)["parameters"]["retry_after"])
                except Exception:
                    wait = 3
                time.sleep(min(wait, 10))
            elif e.code >= 500:
                time.sleep(2 * attempt)
            else:
                return False  # 4xx: retrying the same request will not help
        except Exception as e:
            print(f"Telegram error: {type(e).__name__}: {e}")
            time.sleep(2 * attempt)
    return False


def build_alert(name, price, pin_ok):
    when = datetime.now(IST).strftime("%d %b, %I:%M:%S %p")
    pin_line = (
        f"📍 Pincode <b>{PINCODE}</b> ✅"
        if pin_ok
        else f"📍 Pincode <b>{PINCODE}</b> ⚠️ not confirmed - re-check at checkout"
    )
    return "\n".join([
        "🚨🚨🚨 <b>PRIORITY ALERT - IN STOCK!</b> 🚨🚨🚨",
        "",
        f"🏎️ <b>{html.escape(name)}</b>",
        f"💰 <b>{html.escape(price)}</b>" if price else "💰 Price: see page",
        pin_line,
        f"🕐 {when} IST",
        "",
        "🔥 <b>BUY NOW - IT CAN SELL OUT IN MINUTES!</b> 🔥",
    ])


def send_alert(name, url, direct_url, price, pin_ok):
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": build_alert(name, price, pin_ok),
        "parse_mode": "HTML",
        "disable_notification": False,  # always make noise
        "reply_markup": {
            "inline_keyboard": [[{"text": "🛒  BUY NOW", "url": url}]]
        },
        # product photo above the text
        "link_preview_options": {
            "url": direct_url or url,
            "prefer_large_media": True,
            "show_above_text": True,
        },
    }
    if _tg("sendMessage", payload):
        return True
    payload.pop("link_preview_options")  # retry once without the fancy preview
    return _tg("sendMessage", payload)


def send_health_alert(unreadable, total, reason):
    text = (
        "⚠️ <b>FirstCry tracker can't read the product pages</b>\n"
        f"{unreadable}/{total} unreadable this run.\n"
        f"Last reason: <code>{html.escape(reason)[:200]}</code>\n\n"
        "Open GitHub -> Actions -> latest run for the log (and the "
        "'debug-screenshots' artifact). I'll remind you again in "
        f"{HEALTH_ALERT_EVERY_HOURS}h if it keeps failing."
    )
    return _tg("sendMessage", {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    })


# ============================================================
# PAGE READING
#
# FirstCry product pages are rendered by JavaScript, and the raw page also
# contains HIDDEN "Add to cart" / "Notify me" templates (cart drawer, shortlist,
# notify pop-up). Matching text on the whole page therefore lies. This probe
# only counts elements that are actually VISIBLE, near the top of the page
# (where the product's own buttons live), and not in the header/footer.
# ============================================================

PROBE_JS = r"""
(PIN) => {
  const norm = (t) => (t || '').replace(/\s+/g, ' ').trim();
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    try {
      if (typeof el.checkVisibility === 'function' &&
          !el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) return false;
    } catch (e) {}
    return true;
  };
  const yOf = (el) => el.getBoundingClientRect().top + window.scrollY;
  const xOf = (el) => el.getBoundingClientRect().left + window.scrollX;
  const skip = (el) => !!el.closest('header, nav, footer, a[href*="mynotifyme"]');
  const REGION = 1600;   // product buttons sit in the top part of the page

  const BUY = /^(add to cart|add to bag|buy now|buy it now)$/;
  const OOS = /(out of stock|sold out|notify me|currently unavailable)/i;
  const UNDELIV = /(not (deliverable|serviceable|available)|cannot be delivered|unable to deliver|unserviceable)[^.]{0,60}(pin ?code|location|address|area)|(pin ?code|location|area)[^.]{0,60}(not (deliverable|serviceable|available)|unserviceable)/i;

  const buy = [], buyOff = [], oos = [];
  let undeliverable = '';
  const seen = new Set();

  const nodes = document.querySelectorAll(
    'a, button, input[type="button"], input[type="submit"], [role="button"], div, span, p, label, li');
  for (const el of nodes) {
    if (el.children.length > 4) continue;               // containers, not buttons/labels
    const raw = el.tagName === 'INPUT' ? el.value : (el.innerText || '');
    if (!raw || raw.length > 140) continue;
    const t = norm(raw);
    if (!t) continue;
    const words = t.toLowerCase().replace(/[^a-z ]/g, ' ').replace(/\s+/g, ' ').trim();
    const isBuy = BUY.test(words);
    const isOos = !isBuy && t.length <= 80 && OOS.test(t);
    const isUndeliv = !isBuy && !isOos && !undeliverable && UNDELIV.test(t);
    if (!isBuy && !isOos && !isUndeliv) continue;
    if (!visible(el) || skip(el)) continue;
    const y = yOf(el), x = xOf(el);
    if (y > REGION || x < -20) continue;
    if (isUndeliv) { undeliverable = t; continue; }
    const k = Math.round(y / 6) + ':' + Math.round(x / 6);   // collapse nested duplicates
    if (seen.has(k)) continue;
    seen.add(k);
    if (isOos) { oos.push(t); continue; }
    const cs = getComputedStyle(el);
    const off = el.disabled === true || el.getAttribute('aria-disabled') === 'true' ||
      cs.pointerEvents === 'none' ||
      /(^|[\s_-])(disabled|disable|inactive)($|[\s_-])/i.test(String(el.className || ''));
    (off ? buyOff : buy).push(t);
  }

  // selling price = biggest visible, non-struck-through rupee amount near the top
  let price = '', best = 0;
  for (const el of document.querySelectorAll('span, div, p, b, strong, label')) {
    if (el.children.length > 2) continue;
    const t = norm(el.innerText || '');
    if (t.length > 14 || !/^(₹|Rs\.?)\s?[\d,]+(\.\d+)?$/.test(t)) continue;
    if (!visible(el) || skip(el) || yOf(el) > 900) continue;
    const cs = getComputedStyle(el);
    if ((cs.textDecorationLine || '').includes('line-through')) continue;
    const fs = parseFloat(cs.fontSize) || 0;
    if (fs > best) { best = fs; price = t; }
  }

  const h1El = Array.from(document.querySelectorAll('h1')).find(visible);
  const bodyText = document.body ? document.body.innerText : '';
  const pinOk = bodyText.includes(PIN) ||
    Array.from(document.querySelectorAll('input')).some((i) => (i.value || '').trim() === PIN);

  return {
    href: location.href, title: document.title || '',
    h1: h1El ? norm(h1El.innerText) : '',
    buy, buyOff, oos, undeliverable, price, pinOk,
  };
}
"""

# Finds the page's own pincode box (and tags it) so Playwright can type into it.
MARK_PIN_BOX_JS = r"""
() => {
  const re = /pin[\s_-]?code|pin(?![a-z])|^pin/i;
  for (const el of document.querySelectorAll('input')) {
    const type = (el.type || 'text').toLowerCase();
    if (!['text', 'tel', 'number', 'search'].includes(type)) continue;
    const attrs = [el.placeholder, el.id, el.name, el.getAttribute('aria-label'), el.className];
    if (!attrs.some((a) => a && re.test(a))) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    el.setAttribute('data-fc-pin', '1');
    return true;
  }
  return false;
}
"""

# Clicks the CHECK / APPLY button next to the tagged pincode box.
CLICK_NEARBY_BUTTON_JS = r"""
() => {
  const box = document.querySelector('[data-fc-pin="1"]');
  if (!box) return false;
  const re = /^(check|apply|submit|update|go|change)$/i;
  let node = box.parentElement;
  for (let i = 0; i < 4 && node; i++, node = node.parentElement) {
    for (const b of node.querySelectorAll('a, button, input[type="button"], input[type="submit"], span, div')) {
      const t = (b.tagName === 'INPUT' ? b.value : (b.innerText || '')).replace(/\s+/g, ' ').trim();
      if (!re.test(t)) continue;
      const r = b.getBoundingClientRect();
      if (r.width < 2 || r.height < 2) continue;
      b.click();
      return true;
    }
  }
  return false;
}
"""


def classify(sig):
    """Turn what the page showed into (status, reason). Unclear -> UNKNOWN, never a guess."""
    href = sig.get("href", "")
    if "/product-detail" not in href:
        return "UNKNOWN", f"not a product page ({href[:80] or 'blank'})"
    title = sig.get("title", "")
    if BLOCK_RE.search(title):
        return "UNKNOWN", f"looks blocked (title: {title[:60]!r})"

    buy = sig.get("buy", [])
    buy_off = sig.get("buyOff", [])
    oos = sig.get("oos", [])

    if len(buy) + len(buy_off) > 6:
        return "UNKNOWN", "too many buy buttons (listing or carousel?)"
    if oos:
        return "OUT_OF_STOCK", f"page shows {oos[0]!r}"
    if sig.get("undeliverable"):
        return "OUT_OF_STOCK", f"not deliverable: {sig['undeliverable'][:80]!r}"
    if buy:
        return "IN_STOCK", "buy button visible"
    if buy_off:
        return "OUT_OF_STOCK", "buy button disabled"
    return "UNKNOWN", "no buy / notify-me button found"


def clean_title(sig):
    h1 = sig.get("h1", "")
    if 8 <= len(h1) <= 200:
        return h1
    t = re.sub(r"\s+for\s*\(.*$", "", sig.get("title", ""))
    return re.sub(r"\s*(Online India|Buy at FirstCry).*$", "", t).strip()


async def read_page(page, wait_s):
    """Poll the page until it shows its product buttons (or wait_s runs out)."""
    end = time.monotonic() + wait_s
    last = {}
    while True:
        try:
            last = await page.evaluate(PROBE_JS, PINCODE)
            decisive = last["buy"] or last["buyOff"] or last["oos"]
            if "/product-detail" in last["href"] and decisive:
                return last
            if BLOCK_RE.search(last.get("title", "")):
                return last  # blocked page: waiting longer will not help
        except Exception:
            pass  # page is mid-navigation; try again
        if time.monotonic() >= end:
            return last or {"href": page.url, "title": ""}
        await page.wait_for_timeout(600)


async def apply_pincode(page):
    """Best effort: type the pincode into the page's own box and press CHECK/APPLY."""
    try:
        if not await page.evaluate(MARK_PIN_BOX_JS):
            return False
        box = page.locator('[data-fc-pin="1"]').first
        await box.fill(PINCODE, timeout=3000)
        if not await page.evaluate(CLICK_NEARBY_BUTTON_JS):
            await box.press("Enter")
        await page.wait_for_timeout(2000)
        return True
    except Exception as e:
        print(f"  (pincode box step skipped: {type(e).__name__})")
        return False


_snapshot_keys = set()


async def snapshot(page, key, force=False):
    # A product's own retry may overwrite its file; other products are capped.
    if not force and key not in _snapshot_keys and len(_snapshot_keys) >= MAX_FAILURE_SNAPSHOTS:
        return
    _snapshot_keys.add(key)  # reserve before awaiting so parallel pages can't overshoot
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        await page.screenshot(path=f"{DEBUG_DIR}/{key}.jpg", type="jpeg",
                              quality=45, timeout=5000)
    except Exception:
        pass


async def read_product(page, url):
    await page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
    sig = await read_page(page, READ_TIMEOUT_S)
    status, reason = classify(sig)

    # Pincode not visible on the page yet -> apply it through the page's own box
    # and read again, so availability reflects 600075 rather than a default.
    if status != "UNKNOWN" and not sig.get("pinOk"):
        if await apply_pincode(page):
            sig2 = await read_page(page, 6)
            status2, reason2 = classify(sig2)
            if status2 != "UNKNOWN":
                sig, status, reason = sig2, status2, reason2

    href = sig.get("href", "")
    return Result(
        status=status,
        reason=reason,
        title=clean_title(sig),
        price=sig.get("price", ""),
        pin_ok=bool(sig.get("pinOk")),
        direct_url=href.split("?")[0] if "/product-detail" in href else "",
        buy=sig.get("buy", []),
        oos=sig.get("oos", []),
    )


async def check_product(context, key, url, debug):
    res = Result(reason="not attempted")
    for attempt in (1, 2):  # one retry for unreadable pages
        page = await context.new_page()
        try:
            res = await read_product(page, url)
        except Exception as e:
            res = Result(reason=f"{type(e).__name__}: {str(e)[:120]}")
        if debug:
            await snapshot(page, key, force=True)
        elif res.status == "UNKNOWN":
            await snapshot(page, key)
        try:
            await page.close()
        except Exception:
            pass
        if res.status != "UNKNOWN" or "blocked" in res.reason:
            break  # decided, or blocked (an instant retry will not help)
        await asyncio.sleep(1.5)
    return res


# ============================================================
# BROWSER
# ============================================================


async def _skip_heavy(route):
    try:
        if route.request.resource_type in ("image", "media", "font"):
            await route.abort()
        else:
            await route.continue_()
    except Exception:
        pass


async def launch_browser(pw):
    args = [
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-blink-features=AutomationControlled",
        "--disable-infobars",
        "--window-size=1920,1080",
    ]
    try:
        # Google Chrome is preinstalled on GitHub's ubuntu runners: no download, no apt.
        return await pw.chromium.launch(channel="chrome", headless=True, args=args)
    except Exception as e:
        print(f"System Chrome unavailable ({type(e).__name__}); using bundled Chromium")
        return await pw.chromium.launch(headless=True, args=args)


async def scan(products, debug, on_result):
    """Check every product (a few at a time). Calls on_result as EACH one finishes."""
    results = {}
    async with async_playwright() as pw:
        browser = await launch_browser(pw)
        major = browser.version.split(".")[0]
        context = await browser.new_context(
            viewport={"width": 1920, "height": 1080},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
            ),
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
        )
        await context.add_cookies([
            {"name": name, "value": PINCODE, "domain": ".firstcry.com", "path": "/"}
            for name in ("pcode", "location_pincode", "pincode")
        ])
        await context.route("**/*", _skip_heavy)

        sem = asyncio.Semaphore(CONCURRENCY)

        async def worker(label, url):
            key = key_of(url)
            async with sem:
                res = await check_product(context, key, url, debug)
            results[key] = res
            try:
                await on_result(label, url, res)
            except Exception as e:  # an alert problem must not kill the other checks
                print(f"[{key}] on_result error: {type(e).__name__}: {e}")

        tasks = [asyncio.create_task(worker(l, u)) for l, u in products]
        _, pending = await asyncio.wait(tasks, timeout=RUN_DEADLINE_S)
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await context.close()
        await browser.close()

    for _, url in products:  # anything cut off by the deadline counts as unreadable
        results.setdefault(key_of(url), Result(reason=f"timed out after {RUN_DEADLINE_S}s"))
    return results


# ============================================================
# MAIN PASS
# ============================================================


def fmt_line(key, label, res):
    name = (label or res.title or "")[:45]
    return (f"[{key}] {res.status:<12} price={res.price or '-':<8} "
            f"pin={'OK' if res.pin_ok else '?'} buy={res.buy} oos={res.oos} "
            f"| {name} | {res.reason}")


async def run(debug=False):
    started = time.monotonic()
    now = utcnow()
    state = load_state()
    snapshot_before = json.dumps(state, sort_keys=True)

    hb = parse_iso(state.get("heartbeat"))
    if hb is None or now - hb > timedelta(days=HEARTBEAT_EVERY_DAYS):
        state["heartbeat"] = iso(now)

    valid = {key_of(u) for _, u in PRODUCTS}
    for stale in [k for k in state["notified"] if k not in valid]:
        del state["notified"][stale]

    # Skip anything still inside its cooldown - not even opened this run.
    todo = []
    for label, url in PRODUCTS:
        key = key_of(url)
        last = parse_iso(state["notified"].get(key))
        if last and now - last < COOLDOWN:
            left = int((COOLDOWN - (now - last)).total_seconds() // 60) + 1
            print(f"[{key}] cooling down - tracked again in ~{left} min")
            continue
        todo.append((label, url))

    async def on_result(label, url, res):
        key = key_of(url)
        print(fmt_line(key, label, res))
        if res.status != "IN_STOCK":
            return
        name = label or res.title or key
        sent = await asyncio.to_thread(
            send_alert, name, url, res.direct_url, res.price, res.pin_ok)
        if sent:
            state["notified"][key] = iso(utcnow())
            save_state(state)  # write immediately; the workflow commits it afterwards
            print(f"[{key}] ALERT SENT - quiet for {COOLDOWN_MINUTES} min")
        else:
            print(f"[{key}] ALERT FAILED to send - will try again next run")

    results = await scan(todo, debug, on_result) if todo else {}

    unreadable = [r for r in results.values() if r.status == "UNKNOWN"]
    if todo and len(unreadable) == len(todo):
        last = parse_iso(state.get("last_health_alert"))
        if last is None or utcnow() - last >= timedelta(hours=HEALTH_ALERT_EVERY_HOURS):
            if await asyncio.to_thread(
                    send_health_alert, len(unreadable), len(todo), unreadable[0].reason):
                state["last_health_alert"] = iso(utcnow())

    if json.dumps(state, sort_keys=True) != snapshot_before:
        save_state(state)

    in_stock = sum(1 for r in results.values() if r.status == "IN_STOCK")
    print(f"--- done in {time.monotonic() - started:.0f}s | checked {len(todo)}/"
          f"{len(PRODUCTS)} | in stock {in_stock} | unreadable {len(unreadable)} ---")


def test_alert():
    label, url = PRODUCTS[0]
    ok = send_alert(label, url, "", "₹599", True)
    print("Test alert sent." if ok else
          "Test alert FAILED - check TELEGRAM_TOKEN / TELEGRAM_CHAT_ID.")
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--test-alert", action="store_true")
    args = ap.parse_args()

    if args.test_alert:
        sys.exit(test_alert())
    try:
        asyncio.run(run(args.debug))
    except Exception as e:  # never fail the scheduled job (no email storm); the next run retries
        print(f"Unexpected error: {type(e).__name__}: {e}")
    sys.exit(0)


if __name__ == "__main__":
    main()
