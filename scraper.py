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

# This URL does the hard work for us: excludeOutOfStock=true
# means every card that appears here is, by the site's own
# definition, currently in stock. We no longer need to guess at
# page text, button states, or deliverability banners at all -
# if a product shows up in this listing, it's available; if it
# stops showing up, it isn't.
TARGET_URL = (
    "https://www.firstcry.com/hotwheels/5/0/113"
    "?sort=bestseller&q=ard_hot%20wheels"
    "&ref2=q_ard_hot%20wheels&asid=53241"
    "#sort=bestseller&cat=5&pcode=600075&index=undefined"
    "&excludeOutOfStock=true&prices=p1,p2,p3"
)

# Optional priority list (Products.txt) - if a newly in-stock
# product matches one of these, its alert gets a special
# priority marker. Not required for the tracker to work at all.
WATCHLIST_FILE = "Products.txt"

CHECK_INTERVAL_SECONDS = 5 * 60  # 5 minutes

DATA_FILE = "product_state.json"           # current in-stock snapshot
STOCK_LOG_FILE = "stock_log.json"          # every "came in stock" event, for the daily summary
SUMMARY_STATE_FILE = "daily_summary_state.json"
DEBUG_SCREENSHOT = "debug_screenshot.png"

# If fewer than this many in-stock cards are found, assume
# something went wrong (blocked, layout change, network issue)
# rather than treating it as "everything went out of stock".
MIN_EXPECTED_HITS = 15

# If a single run finds more new arrivals than this, collapse
# them into one digest message instead of flooding Telegram
# with that many individual pings in a row.
MAX_INDIVIDUAL_ALERTS = 15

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
# TEXT HELPERS
#
# Ported from the original, proven card-based scraper. These
# operate on compact card text (a few lines), not a full page,
# which is a much safer context for this kind of pattern
# matching than the full product-detail pages we were fighting
# with before.
# ============================================================

UI_LABELS = (
    "Added to Cart",
    "Shortlisted",
    "Already Viewed",
    "New",
    "Bestseller",
    "INTERNATIONAL",
    "ADD TO CART",
    "Shortlist",
)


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


def extract_title(raw, text):

    """
    First preference: image alt text.
    Fallback: search card text while ignoring Club Cash,
    prices, ratings, and UI labels.
    """

    img_alt = clean_text(raw.get("imgAlt", ""))

    if img_alt and not is_club_cash_text(img_alt):

        if not re.fullmatch(r"₹?\s*[\d,]+(?:\.\d+)?", img_alt):
            return img_alt

    lines = [
        clean_text(x)
        for x in text.splitlines()
        if clean_text(x)
    ]

    for line in lines:

        if not line:
            continue

        if is_club_cash_text(line):
            continue

        if line in UI_LABELS:
            continue

        if re.search(r"\d+\s*Ratings?", line, re.I):
            continue

        if re.fullmatch(r"(₹|Rs\.?)?\s*[\d,]+(?:\.\d+)?", line, re.I):
            continue

        if re.search(r"\bMRP\b|\bdiscount\b|\bclub\s*price\b", line, re.I):
            continue

        if re.search(r"\d+\s*(left|pieces?)\b", line, re.I):
            continue

        return line

    return "Unknown product"


def extract_price(text):

    """
    Extract the real selling price from card text.

    Deliberately does NOT trust the first bare number after
    "Ratings)" - FirstCry cards often contain lines like
    "Buy & Earn Club Cash upto : 26", which would otherwise get
    misread as a ₹26 price. Club Cash lines are filtered out
    entirely before any number is considered.

    Priority: explicit ₹/Rs price -> a price-labelled line ->
    a standalone price-looking number.
    """

    if not text:
        return None

    filtered_lines = []

    for line in text.splitlines():

        line = clean_text(line)

        if not line:
            continue

        if is_club_cash_text(line):
            continue

        filtered_lines.append(line)

    filtered_text = "\n".join(filtered_lines)

    rupee_patterns = [
        r"₹\s*([\d,]+(?:\.\d+)?)",
        r"Rs\.?\s*([\d,]+(?:\.\d+)?)",
    ]

    for pattern in rupee_patterns:

        matches = re.findall(pattern, filtered_text, re.I)

        for value in matches:

            try:
                candidate = float(value.replace(",", ""))
            except ValueError:
                continue

            if candidate >= 1:
                return candidate

    price_keywords = (
        "price",
        "selling price",
        "sale price",
        "deal price",
        "offer price",
    )

    for line in filtered_lines:

        lower = line.lower()

        if any(keyword in lower for keyword in price_keywords):

            numbers = re.findall(r"[\d,]+(?:\.\d+)?", line)

            for value in numbers:

                try:
                    candidate = float(value.replace(",", ""))
                except ValueError:
                    continue

                if 50 <= candidate <= 10000:
                    return candidate

    for line in filtered_lines:

        line = line.strip()

        if not re.fullmatch(r"[\d,]+(?:\.\d+)?", line):
            continue

        try:
            candidate = float(line.replace(",", ""))
        except ValueError:
            continue

        if 50 <= candidate <= 10000:
            return candidate

    return None


def extract_status(text):

    """
    Informational only - the excludeOutOfStock=true listing
    already guarantees everything here is available. This just
    adds a nice "Low Stock (N left)" detail to alerts when
    present, and is never used to decide availability itself.
    """

    if not text:
        return "In Stock"

    if re.search(r"out\s*of\s*stock|notify\s*me", text, re.I):
        return "Out of Stock"

    low_stock = re.search(r"(\d+)\s*(?:Left|left)\b", text)

    if low_stock:
        return f"Low Stock ({low_stock.group(1)} left)"

    return "In Stock"


# ============================================================
# WATCHLIST LOADING (Products.txt) - optional priority highlight
# ============================================================

def load_watchlist(path=WATCHLIST_FILE):

    """
    Loads the optional priority list. If a newly in-stock
    product's id matches one of these, its alert gets a special
    marker. Missing or empty file just means no highlighting -
    the tracker still works fine for everything else.
    """

    watchlist = {}

    if not os.path.exists(path):

        print(
            f"Watchlist file not found: {path} - "
            f"continuing without priority highlighting."
        )

        return watchlist

    try:

        with open(path, "r", encoding="utf-8-sig") as f:
            lines = f.readlines()

    except Exception as e:

        print(f"Error reading watchlist file: {e}")

        return watchlist

    for raw_line in lines:

        line = raw_line.rstrip("\r\n")

        if not line.strip():
            continue

        m = re.search(r"https?://\S+", line)

        if not m:
            continue

        url = clean_text(m.group())

        title = clean_text(line[: m.start()])

        id_match = re.search(r"/(\d+)/product-detail", url)

        if not id_match:
            continue

        pid = id_match.group(1)

        watchlist[pid] = {
            "title": title or "Unnamed product",
            "url": url,
        }

    print(f"Loaded {len(watchlist)} priority product(s) from {path}")

    return watchlist


# ============================================================
# PAGINATION
# ============================================================

def load_more_products(page, max_clicks=50):

    """
    Repeatedly clicks 'Show More Products'.

    Stops when: the button disappears, the product count stops
    increasing, or max_clicks is reached. Raised well above the
    original default since this category comfortably holds
    200+ products.
    """

    last_count = -1
    i = 0

    for i in range(max_clicks):

        cards_now = page.evaluate(
            r"""
            document.querySelectorAll(
                'a[href*="/product-detail"]'
            ).length
            """
        )

        print(f"Pagination step {i + 1}: {cards_now} product-detail links")

        if cards_now == last_count:
            break

        last_count = cards_now

        button = page.get_by_text("Show More Products", exact=False)

        try:

            if button.count() == 0:
                break

            button.first.scroll_into_view_if_needed(timeout=5000)

            button.first.click(timeout=5000)

            page.wait_for_timeout(2000)

        except Exception as e:

            print(f"Stopped pagination: {e}")

            break

    print(f"Pagination done after {i + 1} step(s).")


# ============================================================
# CARD EXTRACTION
# ============================================================

def extract_products_from_page(page):

    """
    Finds product cards using /product-detail links. The card
    is identified by walking up the DOM until an ancestor
    containing ADD TO CART is found.
    """

    raw_cards = page.evaluate(
        r"""
        () => {

            const out = [];
            const seenCards = new Set();

            const anchors = Array.from(
                document.querySelectorAll('a[href*="/product-detail"]')
            );

            for (const a of anchors) {

                const href = a.getAttribute('href') || '';
                const m = href.match(/\/(\d+)\/product-detail/);

                if (!m) continue;

                let node = a;
                let card = null;

                for (let i = 0; i < 10 && node; i++) {

                    node = node.parentElement;

                    if (!node) break;

                    const t = node.innerText || '';

                    if (t.includes('ADD TO CART')) {
                        card = node;
                        break;
                    }
                }

                if (!card) continue;
                if (seenCards.has(card)) continue;

                seenCards.add(card);

                const img = card.querySelector('img[alt]');

                out.push({
                    id: m[1],
                    href: href,
                    imgAlt: img ? img.getAttribute('alt') : '',
                    cardText: card.innerText || ''
                });
            }

            return out;
        }
        """
    )

    return raw_cards


# ============================================================
# PARSE CARD
# ============================================================

def parse_card(raw):

    text = raw.get("cardText", "") or ""

    title = extract_title(raw, text)

    price = extract_price(text)

    status = extract_status(text)

    if is_club_cash_text(title):

        print(f"Skipping Club Cash pseudo-product: {title}")

        return None

    if not title or title == "Unknown product":

        print("Skipping product with no valid title")

        return None

    url = raw["href"]

    if not url.startswith("http"):

        url = (
            "https://www.firstcry.com"
            + (url if url.startswith("/") else "/" + url)
        )

    return {
        "id": raw["id"],
        "title": title,
        "url": url,
        "price": price,
        "status": status,
    }


# ============================================================
# BROWSER SCRAPER
# ============================================================

def fetch_products_via_browser():

    """
    Scrapes the excludeOutOfStock=true listing in full. Every
    card that comes back from this is, by definition, currently
    in stock - no per-product page visits, no text-based
    availability guessing needed.
    """

    current_data = {}

    diagnostics = {
        "final_url": "",
        "title": "",
        "snippet": "",
        "status": None,
    }

    browser = None
    page = None

    with sync_playwright() as p:

        try:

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

            page = context.new_page()

            page.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', "
                "{ get: () => undefined });"
            )

            # Belt-and-suspenders on pincode: set it as a cookie
            # AND rely on the pcode= value already embedded in
            # TARGET_URL's hash, since we don't know for certain
            # which mechanism FirstCry's front-end actually reads.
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

            print("Loading FirstCry homepage first...")

            page.goto(
                "https://www.firstcry.com/",
                wait_until="domcontentloaded",
                timeout=60000
            )

            page.wait_for_timeout(2000)

            print(f"Navigating to {TARGET_URL}")

            res = page.goto(
                TARGET_URL,
                wait_until="domcontentloaded",
                timeout=60000
            )

            diagnostics["status"] = res.status if res else None

            # The exclude-out-of-stock / pincode filters live in
            # the URL's hash fragment, which is applied by this
            # page's own JavaScript AFTER the initial load, not
            # by the server. Give it real time to run before we
            # start reading the DOM.
            page.wait_for_timeout(4000)

            diagnostics["final_url"] = page.url
            diagnostics["title"] = page.title()

            try:
                diagnostics["snippet"] = page.inner_text("body")[:600]
            except Exception:
                diagnostics["snippet"] = ""

            page.screenshot(path=DEBUG_SCREENSHOT)

            load_more_products(page)

            raw_cards = extract_products_from_page(page)

            print(f"Found {len(raw_cards)} raw product cards after pagination.")

            for raw in raw_cards:

                parsed = parse_card(raw)

                if parsed is None:
                    continue

                current_data[parsed["id"]] = {
                    "title": parsed["title"],
                    "url": parsed["url"],
                    "price": parsed["price"],
                    "status": parsed["status"],
                }

                print(
                    f"IN STOCK: {parsed['title']} | "
                    f"₹{parsed['price']} | {parsed['status']}"
                )

            return (current_data, len(raw_cards), diagnostics)

        except Exception as e:

            print(f"Scraper error: {e}")

            diagnostics["snippet"] = f"Exception: {e}"

            try:
                if page is not None:
                    page.screenshot(path=DEBUG_SCREENSHOT)
            except Exception:
                pass

            return (current_data, 0, diagnostics)

        finally:

            if browser is not None:
                browser.close()


# ============================================================
# NOTIFICATIONS
# ============================================================

def build_new_arrival_message(item, is_priority):

    price_str = f"₹{item['price']:.0f}" if item.get("price") else "Price not shown"

    if is_priority:
        header = "🎯🔥 *PRIORITY WATCHLIST ITEM - NOW IN STOCK!* 🔥🎯"
    else:
        header = "🆕 *New In Stock*"

    return (
        f"{header}\n"
        f"-----------------------------------\n"
        f"*{item['title']}*\n\n"
        f"💰 *Price:* {price_str}\n"
        f"📦 *Status:* {item['status']}\n"
        f"🕐 *Time:* {now_time_str()} IST\n\n"
        f"🔗 [BUY NOW]({item['url']})"
    )


def build_cold_start_message(count):

    return (
        f"🚀 *FirstCry Watchlist Tracker Started*\n\n"
        f"Found *{count}* products currently in stock in this "
        f"category. This is the starting baseline - from the "
        f"next check onward, you'll get an alert the moment "
        f"anything new comes into stock.\n\n"
        f"Checking every {CHECK_INTERVAL_SECONDS // 60} minutes."
    )


def build_batch_digest_message(items):

    lines = [
        f"🆕 *{len(items)} New Products In Stock*",
        "-----------------------------------",
    ]

    for item in items:

        price_str = f"₹{item['price']:.0f}" if item.get("price") else "N/A"

        lines.append(
            f"\n• *{item['title']}* ({price_str})\n"
            f"  🔗 [View]({item['url']})"
        )

    return "\n".join(lines)


def build_daily_summary(log, date_str, total_tracked):

    todays_log = [e for e in log if e.get("date") == date_str]

    if not todays_log:

        return (
            f"🌙 *Daily Watchlist Summary - {date_str}*\n"
            f"-----------------------------------\n"
            f"No new products came into stock today. "
            f"Currently tracking {total_tracked} in-stock product(s)."
        )

    by_product = {}

    for entry in todays_log:
        by_product.setdefault(entry["id"], []).append(entry)

    lines = [
        f"🌙 *Daily Watchlist Summary - {date_str}*",
        "-----------------------------------",
        f"{len(by_product)} product(s) came into stock today "
        f"({len(todays_log)} total appearance event(s)):",
    ]

    for entries in by_product.values():

        title = entries[0]["title"]

        times = ", ".join(e["time"] for e in entries)

        lines.append(f"\n• *{title}*\n  {len(entries)}x -> {times}")

    return "\n".join(lines)


# ============================================================
# DIFFING + ALERTING
# ============================================================

def process_snapshot(old_data, current_data, watchlist, log, is_cold_start):

    """
    Compares this run's in-stock snapshot against the previous
    one and sends the appropriate Telegram alert(s).

    - Cold start (no previous snapshot): one baseline message,
      nothing logged as a "new arrival" event.
    - New arrivals (in current, not in old): individual alerts
      (or one collapsed digest if there are a lot at once),
      each logged for the daily summary. Watchlist matches get
      a priority marker.
    - Items that dropped out of the snapshot (went out of
      stock): silently untracked, no notification.

    Returns the list of newly-arrived items (for testing /
    logging purposes).
    """

    if is_cold_start:

        send_telegram_alert(
            build_cold_start_message(len(current_data))
        )

        return []

    new_ids = [
        pid for pid in current_data
        if pid not in old_data
    ]

    new_items = [current_data[pid] for pid in new_ids]

    if not new_items:
        return []

    for pid, item in zip(new_ids, new_items):

        log.append({
            "id": pid,
            "title": item["title"],
            "url": item["url"],
            "price": item["price"],
            "date": today_str(),
            "time": now_time_str(),
        })

    if len(new_items) > MAX_INDIVIDUAL_ALERTS:

        print(
            f"{len(new_items)} new arrivals this run - "
            f"sending one collapsed digest instead of "
            f"individual alerts."
        )

        send_telegram_alert(build_batch_digest_message(new_items))

        return new_items

    for pid, item in zip(new_ids, new_items):

        is_priority = pid in watchlist

        print(
            f"NEW ARRIVAL{' (PRIORITY)' if is_priority else ''}: "
            f"{item['title']}"
        )

        send_telegram_alert(
            build_new_arrival_message(item, is_priority)
        )

        time.sleep(1)  # be gentle with Telegram's rate limits

    return new_items


def prune_log(log):

    cutoff = (
        now_ist() - timedelta(days=LOG_RETENTION_DAYS)
    ).strftime("%Y-%m-%d")

    return [e for e in log if e.get("date", "") >= cutoff]


def maybe_send_daily_summary(total_tracked, log, summary_state):

    now = now_ist()

    date_str = now.strftime("%Y-%m-%d")

    cutoff_reached = (
        (now.hour, now.minute) >= (DAILY_SUMMARY_HOUR, DAILY_SUMMARY_MINUTE)
    )

    already_sent = summary_state.get("last_sent_date") == date_str

    if cutoff_reached and not already_sent:

        print(f"Sending daily summary for {date_str}")

        send_telegram_alert(
            build_daily_summary(log, date_str, total_tracked)
        )

        summary_state["last_sent_date"] = date_str


# ============================================================
# MAIN LOOP (persistent, checks every CHECK_INTERVAL_SECONDS)
# ============================================================

def run_forever():

    while True:

        pass_start = time.time()

        try:
            run_once()
        except Exception as e:
            print(f"Unexpected top-level error: {e}")

        elapsed = time.time() - pass_start

        sleep_time = max(0, CHECK_INTERVAL_SECONDS - elapsed)

        print(
            f"Cycle took {elapsed:.1f}s, sleeping {sleep_time:.1f}s "
            f"(next cycle ~{CHECK_INTERVAL_SECONDS / 60:.0f} min "
            f"after this one started)"
        )

        time.sleep(sleep_time)


# ============================================================
# ONE-OFF / DEBUG MODES
# ============================================================

def run_once(debug=False):

    """
    Does a single full scrape-and-diff pass, then exits. This
    is the mode a scheduled CI run (GitHub Actions) should call.
    """

    watchlist = load_watchlist()

    cache_exists = os.path.exists(DATA_FILE)

    old_data = load_json(DATA_FILE, {})

    log = load_json(STOCK_LOG_FILE, [])

    summary_state = load_json(SUMMARY_STATE_FILE, {})

    try:

        current_data, raw_hits, diag = fetch_products_via_browser()

    except Exception as e:

        # Never let a scrape error crash the whole process - that
        # would fail the CI job and, worse, skip saving state.
        print(f"Scrape failed entirely: {e}")

        send_telegram_alert(
            f"⚠️ Watchlist tracker hit an error this run:\n"
            f"`{e}`\nWill retry next scheduled run."
        )

        return

    if debug:

        print(
            f"\n--- DEBUG diagnostics ---\n"
            f"Final URL: {diag['final_url']}\n"
            f"Page title: {diag['title']}\n"
            f"HTTP status: {diag['status']}\n"
            f"Snippet:\n{diag['snippet']}\n"
            f"--- end diagnostics ---\n"
        )

    if raw_hits < MIN_EXPECTED_HITS:

        msg = (
            f"⚠️ *FirstCry scrape looks broken* ({PINCODE})\n"
            f"-----------------------------------\n"
            f"Only found *{raw_hits}* product card(s).\n"
            f"Landed on: `{diag['final_url']}`\n"
            f"Page title: {diag['title']}\n"
            f"HTTP status: {diag['status']}\n\n"
            f"Text snippet:\n```\n{diag['snippet'][:400]}\n```\n\n"
            f"Not touching the saved state this run."
        )

        send_telegram_alert(msg)

        send_telegram_photo(
            DEBUG_SCREENSHOT,
            caption=f"Diagnostic screenshot ({PINCODE})"
        )

        return

    process_snapshot(
        old_data,
        current_data,
        watchlist,
        log,
        is_cold_start=not cache_exists
    )

    save_json(DATA_FILE, current_data)

    log = prune_log(log)

    save_json(STOCK_LOG_FILE, log)

    maybe_send_daily_summary(len(current_data), log, summary_state)

    save_json(SUMMARY_STATE_FILE, summary_state)

    print(
        f"\n--- Pass complete: {len(current_data)} "
        f"currently in stock ---"
    )


def preview_summary():

    log = load_json(STOCK_LOG_FILE, [])
    current_data = load_json(DATA_FILE, {})

    print(
        build_daily_summary(
            log,
            today_str(),
            len(current_data)
        )
    )


# ============================================================
# ENTRY POINT
#
#   python3 scraper.py                -> run forever (5-min loop)
#   python3 scraper.py --once         -> single check pass, then exit
#   python3 scraper.py --once --debug -> single pass + diagnostics dump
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
