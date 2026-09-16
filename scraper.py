import os
import re
import sys
import json
import time
import requests
from datetime import datetime, timezone, timedelta
from playwright.sync_api import sync_playwright


# ============================================================
# CONFIGURATION
# ============================================================

PINCODE = "600075"

WATCHLIST_FILE = "Products.txt"

CHECK_INTERVAL_SECONDS = 5 * 60  # 5 minutes
DELAY_BETWEEN_PRODUCTS_SECONDS = 2

STATE_FILE = "product_state.json"          # last known status per product
STOCK_LOG_FILE = "stock_log.json"          # every "came in stock" event, for the daily summary
SUMMARY_STATE_FILE = "daily_summary_state.json"
DEBUG_SCREENSHOT = "debug_screenshot.png"

LOG_RETENTION_DAYS = 7

IST = timezone(timedelta(hours=5, minutes=30))

DAILY_SUMMARY_HOUR = 23
DAILY_SUMMARY_MINUTE = 55

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")


# ============================================================
# TELEGRAM
# ============================================================

def send_telegram_alert(message):

    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):

        print(
            "Telegram not configured, skipping alert:\n"
            f"{message}"
        )

        return

    try:

        url = (
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
            f"/sendMessage"
        )

        resp = requests.post(
            url,
            data={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": message,
                "parse_mode": "Markdown",
                "disable_web_page_preview": False,
            },
            timeout=15,
        )

        if resp.status_code != 200:
            print(
                f"Telegram send failed: "
                f"{resp.status_code} {resp.text}"
            )

    except Exception as e:

        print(f"Telegram error: {e}")


def send_telegram_photo(path, caption=""):

    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):

        print("Telegram not configured, skipping photo.")

        return

    if not os.path.exists(path):

        print(f"Screenshot not found: {path}")

        return

    try:

        url = (
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
            f"/sendPhoto"
        )

        with open(path, "rb") as f:

            resp = requests.post(
                url,
                data={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "caption": caption,
                },
                files={"photo": f},
                timeout=30,
            )

        if resp.status_code != 200:
            print(
                f"Telegram photo failed: "
                f"{resp.status_code} {resp.text}"
            )

    except Exception as e:

        print(f"Telegram photo error: {e}")


# ============================================================
# TIME HELPERS (IST, regardless of the server's own timezone)
# ============================================================

def now_ist():

    return datetime.now(IST)


def today_str():

    return now_ist().strftime("%Y-%m-%d")


def now_str():

    return now_ist().strftime("%Y-%m-%d %H:%M:%S")


def now_time_str():

    return now_ist().strftime("%I:%M %p")


# ============================================================
# GENERIC JSON STATE HELPERS
# ============================================================

def load_json(path, default):

    if os.path.exists(path):

        try:

            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)

        except Exception as e:

            print(f"Error loading {path}: {e}")

            return default

    return default


def save_json(path, data):

    try:

        with open(path, "w", encoding="utf-8") as f:

            json.dump(
                data,
                f,
                indent=2,
                ensure_ascii=False
            )

    except Exception as e:

        print(f"Error saving {path}: {e}")


# ============================================================
# TEXT HELPERS (price / stock-status parsing)
# ============================================================

def is_club_cash_text(text):

    if not text:
        return False

    return bool(
        re.search(
            r"buy\s*&?\s*earn\s*club\s*cash",
            text,
            re.I
        )
    )


def clean_text(text):

    if not text:
        return ""

    text = text.replace("\xa0", " ")

    text = re.sub(
        r"\s+",
        " ",
        text
    )

    return text.strip()


def find_title_anchor(body_text, title):

    """
    Finds where the product's OWN title appears on the page.

    This is a far more reliable anchor for price extraction
    than "the first ₹ or ADD TO CART on the page" - that generic
    marker can belong to any unrelated product shown elsewhere
    (recommendations, recently-viewed strips), which is exactly
    what leaked a wrong price through before this existed. The
    product's title reliably sits right next to its own price on
    any real product-detail page, and normally appears near the
    top (its own H1/breadcrumb) - well before any unrelated
    "you may also like" section further down.

    Tries a few prefix lengths (most specific first) in case the
    live page renders the title slightly differently than
    Products.txt.
    """

    if not title:
        return None

    words = re.findall(r"\w+", title)

    if len(words) < 4:
        return None

    for n in (6, 5, 4):

        if len(words) < n:
            continue

        pattern = r"\W*".join(
            re.escape(w) for w in words[:n]
        )

        match = re.search(pattern, body_text, re.I)

        if match:
            return match

    return None


def extract_price(text):

    if not text:
        return None

    # Drop MRP-labelled amounts first, so the (usually lower)
    # actual selling price isn't shadowed by the struck-through
    # original price when both appear in the text.
    text = re.sub(
        r"MRP\s*:?\s*₹\s*[\d,]+(?:\.\d+)?",
        " ",
        text,
        flags=re.I
    )

    lines = text.split("\n")

    candidates = []

    for line in lines:

        if is_club_cash_text(line):
            continue

        for match in re.finditer(
            r"₹\s*([\d,]+(?:\.\d+)?)",
            line
        ):

            raw = match.group(1).replace(",", "")

            try:
                value = float(raw)
            except ValueError:
                continue

            # This scans the WHOLE page now, not just a window
            # around the buy-box, so bound candidates to a sane
            # range for a die-cast toy car. This filters out
            # unrelated figures elsewhere on the page (free
            # shipping thresholds, loyalty point values, other
            # products in a "you may also like" strip) without
            # relying on guessing where the real buy-box sits.
            if 20 <= value <= 8000:
                candidates.append(value)

    if not candidates:
        return None

    # The real selling price is normally the lowest genuine
    # figure left once MRP / Club Cash noise is filtered out.
    return min(candidates)


def check_add_to_cart_disabled(page):

    """
    Finds the element containing "ADD TO CART" (or similar) and
    checks whether it's actually disabled/greyed-out, rather than
    just present as text.

    Text extraction alone cannot tell a live "ADD TO CART" button
    apart from a disabled one - the literal wording is identical
    either way. That's exactly what let an undeliverable-to-this-
    pincode item through as a false "In Stock" when the site
    disables the button without adding any explanatory banner
    text. The DOM knows the difference even when the text doesn't.

    Checks several independent signals, since the real markup
    can't be inspected from here: the standard `disabled`
    property, `aria-disabled`, a class name suggesting a disabled
    state, low opacity (the visual "greyed out" look), and
    pointer-events being blocked.

    Returns True (looks disabled), False (looks enabled/live), or
    None if no matching button-like element could be found at all
    - in which case the caller should fall back to text alone
    rather than guess.
    """

    try:

        return page.evaluate(
            """
            () => {
                const candidates = Array.from(
                    document.querySelectorAll('button, a, div, span, input')
                );

                const target = candidates.find(el => {
                    const t = (el.textContent || '').trim();
                    return t.length > 0 && t.length < 40 &&
                        /add\\s*to\\s*cart|add\\s*to\\s*bag/i.test(t);
                });

                if (!target) {
                    return null;
                }

                const style = window.getComputedStyle(target);

                const classAttr = (
                    target.className && target.className.toString
                        ? target.className.toString()
                        : ''
                ).toLowerCase();

                const attrDisabled = (
                    target.disabled === true ||
                    target.getAttribute('aria-disabled') === 'true' ||
                    target.getAttribute('disabled') !== null ||
                    classAttr.indexOf('disab') !== -1
                );

                const looksGreyedOut = (
                    parseFloat(style.opacity) < 0.7 ||
                    style.pointerEvents === 'none' ||
                    style.cursor === 'not-allowed'
                );

                return attrDisabled || looksGreyedOut;
            }
            """
        )

    except Exception as e:

        print(f"Could not evaluate ADD TO CART button state: {e}")

        return None


def extract_status(text):

    if not text:
        return "Unknown"

    negative_patterns = (
        r"out\s*of\s*stock"
        r"|notify\s*me"
        r"|not\s*deliverable"
        r"|currently\s*unavailable"
        r"|not\s*available\s*(?:in|at)\s*(?:your|this)\s*"
        r"(?:location|area|pincode)"
    )

    if re.search(negative_patterns, text, re.I):
        return "Out of Stock"

    low_stock = re.search(r"(\d+)\s*(?:Left|left)\b", text)

    if low_stock:
        return f"Low Stock ({low_stock.group(1)} left)"

    positive_patterns = r"add\s*to\s*cart|add\s*to\s*bag|buy\s*now"

    if re.search(positive_patterns, text, re.I):
        return "In Stock"

    # Neither a clear negative nor positive signal was found -
    # most likely the page hadn't finished rendering yet, or the
    # buy-box wording doesn't match these patterns. Treat this as
    # inconclusive rather than guessing "in stock", so a half-
    # loaded page can never trigger a false restock alert.
    return "Unknown"


def is_available(status):

    return status not in (
        "Out of Stock",
        "Unknown",
        "Check Failed",
        "Redirected/Delisted",
    )


# ============================================================
# WATCHLIST LOADING (Products.txt)
# ============================================================

def load_watchlist(path=WATCHLIST_FILE):

    """
    Loads the priority product list (Products.txt).

    Expected format: one product per line, title then its
    full FirstCry URL (as exported, tab-separated). Rather
    than relying on an exact delimiter, this just finds the
    http(s) URL on each line and treats everything before it
    as the title - so tabs, extra spaces, or a stray header
    row are all handled the same way.

    Returns an ORDERED list (so products are checked in a
    stable, readable order every cycle):
        [{"id": "24390965", "title": "...", "url": "..."}, ...]
    """

    watchlist = []

    if not os.path.exists(path):

        print(
            f"Watchlist file not found: {path} - "
            f"nothing to track."
        )

        return watchlist

    try:

        with open(path, "r", encoding="utf-8-sig") as f:
            lines = f.readlines()

    except Exception as e:

        print(f"Error reading watchlist file: {e}")

        return watchlist

    seen_ids = set()

    for raw_line in lines:

        line = raw_line.rstrip("\r\n")

        if not line.strip():
            continue

        m = re.search(
            r"https?://\S+",
            line
        )

        if not m:
            continue

        url = clean_text(m.group())

        title = clean_text(line[: m.start()])

        id_match = re.search(
            r"/(\d+)/product-detail",
            url
        )

        if not id_match:
            continue

        pid = id_match.group(1)

        if pid in seen_ids:
            continue

        seen_ids.add(pid)

        watchlist.append({
            "id": pid,
            "title": title or "Unnamed product",
            "url": url,
        })

    print(
        f"Loaded {len(watchlist)} product(s) "
        f"from {path}"
    )

    return watchlist


# ============================================================
# BROWSER SETUP
# ============================================================

def launch_browser(p):

    browser = p.chromium.launch(
        headless=True,
        args=[
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-blink-features=AutomationControlled",
            "--disable-infobars",
            "--window-size=1920,1080",
        ],
    )

    context = browser.new_context(
        viewport={"width": 1920, "height": 1080},
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
    )

    context.add_cookies([
        {
            "name": "pcode",
            "value": PINCODE,
            "domain": ".firstcry.com",
            "path": "/",
        },
        {
            "name": "location_pincode",
            "value": PINCODE,
            "domain": ".firstcry.com",
            "path": "/",
        },
    ])

    page = context.new_page()

    page.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', "
        "{ get: () => undefined });"
    )

    return browser, context, page


# ============================================================
# PER-PRODUCT PAGE CHECK
# ============================================================

def check_single_product(page, product, debug=False):

    """
    Visits ONE product detail page directly and extracts the
    current price + stock status straight from that page.
    """

    pid = product["id"]
    title = product["title"]
    url = product["url"]

    try:

        page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=45000
        )

        try:
            page.wait_for_load_state(
                "networkidle",
                timeout=8000
            )
        except Exception:
            # Fine if it never fully idles - some sites keep
            # background beacons alive forever. Proceed anyway.
            pass

        page.wait_for_timeout(2500)

    except Exception as e:

        print(f"[{pid}] Navigation failed for {title}: {e}")

        return {
            "id": pid,
            "title": title,
            "url": url,
            "price": None,
            "status": "Check Failed",
        }

    # FirstCry sometimes silently redirects a delisted or
    # renamed product's URL to a completely different product.
    # If the page we landed on isn't the one we asked for,
    # nothing on it belongs to this product - reading its price
    # or stock status would misattribute someone else's listing
    # to this one (which is exactly what caused a false restock
    # alert here before this check existed).
    final_url = page.url

    final_id_match = re.search(
        r"/(\d+)/product-detail",
        final_url
    )

    final_id = final_id_match.group(1) if final_id_match else None

    if final_id and final_id != pid:

        print(
            f"[{pid}] Redirected to a different product "
            f"({final_id}) - listing may be delisted: {title}"
        )

        return {
            "id": pid,
            "title": title,
            "url": url,
            "price": None,
            "status": "Redirected/Delisted",
        }

    try:
        body_text = page.inner_text("body")
    except Exception:
        body_text = ""

    # Status is checked against the FULL page text, not a
    # scoped window. A window anchored on "the first ₹ or ADD
    # TO CART" is a guess at where FirstCry's real buy-box sits,
    # and if that guess is wrong, a genuine "Out of Stock" or
    # "not deliverable at this pincode" banner can fall outside
    # the window entirely - which is exactly what caused a false
    # "In Stock" alert on an undeliverable item. Missing a real
    # negative signal is worse here than a rare false one from
    # unrelated page text, so scan everything.
    status = extract_status(body_text)

    # Text alone says "In Stock" whenever the words "ADD TO
    # CART" appear anywhere on the page - true whether the
    # button is actually clickable or greyed out and disabled.
    # Check the real element too, and only let it downgrade an
    # "In Stock" reading (never upgrade one) - if it can't find
    # the button at all, trust the text result as before.
    if status == "In Stock":

        button_disabled = check_add_to_cart_disabled(page)

        if button_disabled is True:

            print(
                f"[{pid}] ADD TO CART text present but the "
                f"button itself is disabled - overriding to "
                f"Out of Stock: {title}"
            )

            status = "Out of Stock"

    # For price, narrow to a window around the product's own
    # title if we can find it - this avoids picking up an
    # unrelated product's price from elsewhere on the page. If
    # the title can't be located at all, report no price rather
    # than risk scanning the whole page and grabbing something
    # that belongs to a different product.
    title_anchor = find_title_anchor(body_text, title)

    if title_anchor:
        window_start = max(0, title_anchor.start() - 200)
        window_end = title_anchor.start() + 3000
        price = extract_price(body_text[window_start:window_end])
    else:
        price = None

    if debug:

        print(
            f"\n--- DEBUG page text for {title} ---\n"
            f"{body_text[:1500]}\n"
            f"--- end page text ---\n"
        )

    return {
        "id": pid,
        "title": title,
        "url": url,
        "price": price,
        "status": status,
    }


# ============================================================
# NOTIFICATIONS
# ============================================================

def build_restock_message(item):

    if item.get("price"):
        price_str = f"₹{item['price']:.0f}"
    else:
        price_str = "Price not detected - check listing"

    return (
        f"🚨🔥 *BACK IN STOCK!* 🔥🚨\n"
        f"-----------------------------------\n"
        f"*{item['title']}*\n\n"
        f"💰 *Price:* {price_str}\n"
        f"📦 *Status:* {item['status']}\n"
        f"🕐 *Time:* {now_time_str()} IST\n\n"
        f"🔗 [BUY NOW]({item['url']})"
    )


def build_daily_summary(log, date_str, watchlist):

    todays_log = [
        entry for entry in log
        if entry.get("date") == date_str
    ]

    if not todays_log:

        return (
            f"🌙 *Daily Watchlist Summary - {date_str}*\n"
            f"-----------------------------------\n"
            f"None of your {len(watchlist)} tracked products "
            f"came into stock today."
        )

    by_product = {}

    for entry in todays_log:
        by_product.setdefault(entry["id"], []).append(entry)

    lines = [
        f"🌙 *Daily Watchlist Summary - {date_str}*",
        "-----------------------------------",
        f"{len(by_product)} of {len(watchlist)} tracked "
        f"product(s) came into stock today:",
    ]

    for entries in by_product.values():

        title = entries[0]["title"]

        times = ", ".join(e["time"] for e in entries)

        lines.append(
            f"\n• *{title}*\n"
            f"  In stock {len(entries)}x -> {times}"
        )

    return "\n".join(lines)


# ============================================================
# ONE FULL CHECK PASS OVER ALL WATCHLIST PRODUCTS
# ============================================================

def run_check_pass(page, watchlist, state, log, debug=False):

    """
    Checks every watchlist product once, in order.

    Mutates `state` (dict: product_id -> last known status) and
    `log` (list of restock events) in place.
    """

    for product in watchlist:

        pid = product["id"]

        result = check_single_product(
            page,
            product,
            debug=debug
        )

        print(
            f"[{now_str()}] {result['title']} -> "
            f"{result['status']} "
            f"(₹{result['price']})"
        )

        if result["status"] == "Check Failed":

            # Don't touch state on a failed navigation - just
            # try this product again next cycle.
            time.sleep(DELAY_BETWEEN_PRODUCTS_SECONDS)

            continue

        prev_status = state.get(pid)

        if result["status"] == "Redirected/Delisted":

            # Only notify the FIRST time this is detected for a
            # given product, not every single cycle - the URL
            # will keep redirecting until the user fixes it in
            # Products.txt, so repeating this every 5 minutes
            # would just be noise.
            if prev_status != "Redirected/Delisted":

                print(f"REDIRECT DETECTED: {result['title']}")

                send_telegram_alert(
                    f"⚠️ *Watchlist URL may be outdated*\n\n"
                    f"*{result['title']}*\n"
                    f"This product's link is redirecting to a "
                    f"different item on FirstCry - it may have "
                    f"been delisted or replaced. Stock checks "
                    f"for it will be skipped until you update "
                    f"the URL in Products.txt.\n\n"
                    f"🔗 {result['url']}"
                )

                time.sleep(1)

            state[pid] = result["status"]

            time.sleep(DELAY_BETWEEN_PRODUCTS_SECONDS)

            continue

        currently_available = is_available(result["status"])

        was_available_before = (
            is_available(prev_status) if prev_status else False
        )

        if currently_available and not was_available_before:

            print(f"RESTOCK: {result['title']}")

            send_telegram_alert(
                build_restock_message(result)
            )

            time.sleep(1)  # be gentle with Telegram's rate limits

            log.append({
                "id": pid,
                "title": result["title"],
                "url": result["url"],
                "price": result["price"],
                "date": today_str(),
                "time": now_time_str(),
            })

        state[pid] = result["status"]

        time.sleep(DELAY_BETWEEN_PRODUCTS_SECONDS)


def prune_log(log):

    cutoff = (
        now_ist() - timedelta(days=LOG_RETENTION_DAYS)
    ).strftime("%Y-%m-%d")

    return [e for e in log if e.get("date", "") >= cutoff]


def maybe_send_daily_summary(watchlist, log, summary_state):

    now = now_ist()

    date_str = now.strftime("%Y-%m-%d")

    cutoff_reached = (
        (now.hour, now.minute)
        >= (DAILY_SUMMARY_HOUR, DAILY_SUMMARY_MINUTE)
    )

    already_sent = summary_state.get("last_sent_date") == date_str

    if cutoff_reached and not already_sent:

        print(f"Sending daily summary for {date_str}")

        send_telegram_alert(
            build_daily_summary(log, date_str, watchlist)
        )

        summary_state["last_sent_date"] = date_str


# ============================================================
# MAIN LOOP (persistent, checks every CHECK_INTERVAL_SECONDS)
# ============================================================

def run_forever():

    startup_watchlist = load_watchlist()

    if not startup_watchlist:

        print("No watchlist products loaded - nothing to track.")

        return

    send_telegram_alert(
        f"🚀 *Watchlist Tracker Started*\n\n"
        f"Now checking *{len(startup_watchlist)}* individual "
        f"product(s) directly, every "
        f"{CHECK_INTERVAL_SECONDS // 60} minutes.\n"
        f"Daily summary goes out around "
        f"{DAILY_SUMMARY_HOUR:02d}:{DAILY_SUMMARY_MINUTE:02d} IST."
    )

    state = load_json(STATE_FILE, {})
    log = load_json(STOCK_LOG_FILE, [])
    summary_state = load_json(SUMMARY_STATE_FILE, {})

    browser = context = page = None

    with sync_playwright() as p:

        while True:

            pass_start = time.time()

            try:

                watchlist = load_watchlist()

                if not watchlist:

                    print("Watchlist is empty this cycle - skipping.")

                else:

                    if browser is None:
                        browser, context, page = launch_browser(p)

                    run_check_pass(page, watchlist, state, log)

                    save_json(STATE_FILE, state)

                    log = prune_log(log)

                    save_json(STOCK_LOG_FILE, log)

                    maybe_send_daily_summary(
                        watchlist,
                        log,
                        summary_state
                    )

                    save_json(SUMMARY_STATE_FILE, summary_state)

            except Exception as e:

                print(f"Check pass failed: {e}")

                send_telegram_alert(
                    f"⚠️ Watchlist tracker hit an error this "
                    f"cycle:\n`{e}`\nWill retry next cycle."
                )

                try:

                    if page is not None:
                        page.screenshot(path=DEBUG_SCREENSHOT)
                        send_telegram_photo(
                            DEBUG_SCREENSHOT,
                            caption="Debug screenshot"
                        )

                except Exception:
                    pass

                try:

                    if browser is not None:
                        browser.close()

                except Exception:
                    pass

                browser = context = page = None

            elapsed = time.time() - pass_start

            sleep_time = max(
                0,
                CHECK_INTERVAL_SECONDS - elapsed
            )

            print(
                f"Cycle took {elapsed:.1f}s, "
                f"sleeping {sleep_time:.1f}s "
                f"(next cycle ~{CHECK_INTERVAL_SECONDS/60:.0f} "
                f"min after this one started)"
            )

            time.sleep(sleep_time)


# ============================================================
# ONE-OFF / DEBUG MODES
# ============================================================

def run_once(debug=False):

    watchlist = load_watchlist()

    if not watchlist:
        print("No watchlist products loaded.")
        return

    state = load_json(STATE_FILE, {})
    log = load_json(STOCK_LOG_FILE, [])

    page = None

    try:

        with sync_playwright() as p:

            browser, context, page = launch_browser(p)

            try:
                run_check_pass(
                    page,
                    watchlist,
                    state,
                    log,
                    debug=debug
                )
            finally:
                browser.close()

    except Exception as e:

        # Whatever happened, don't let it crash the process:
        # a hard crash here would (a) fail the CI job / trigger
        # an email, and worse, (b) skip the save_json calls
        # below entirely, meaning every product checked so far
        # this run would be forgotten - causing the exact
        # "re-alerts on everything" symptom on the next run.
        print(f"Check pass failed partway through: {e}")

        send_telegram_alert(
            f"⚠️ Watchlist tracker hit an error mid-run:\n"
            f"`{e}`\nWhatever was already checked this run "
            f"has been saved. Will retry next scheduled run."
        )

        try:
            if page is not None:
                page.screenshot(path=DEBUG_SCREENSHOT)
        except Exception:
            pass

    # Always persist whatever progress was made, even if the
    # run above failed partway through the product list.
    save_json(STATE_FILE, state)
    save_json(STOCK_LOG_FILE, log)

    print("\n--- Single pass complete (or partially complete) ---")

    for product in watchlist:
        pid = product["id"]
        print(
            f"{product['title']}: "
            f"{state.get(pid, 'not checked this run')}"
        )


def preview_summary():

    watchlist = load_watchlist()
    log = load_json(STOCK_LOG_FILE, [])

    print(
        build_daily_summary(
            log,
            today_str(),
            watchlist
        )
    )


# ============================================================
# ENTRY POINT
#
#   python3 scraper.py              -> run forever (5-min loop)
#   python3 scraper.py --once       -> single check pass, then exit
#   python3 scraper.py --once --debug -> single pass + page-text dump
#   python3 scraper.py --summary-test -> preview today's summary now
# ============================================================

if __name__ == "__main__":

    args = sys.argv[1:]

    if "--summary-test" in args:
        preview_summary()
    elif "--once" in args:
        run_once(debug="--debug" in args)
    else:
        run_forever()
