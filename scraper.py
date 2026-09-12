import os
import re
import json
import time
import requests
from playwright.sync_api import sync_playwright


# ============================================================
# CONFIGURATION
# ============================================================

PINCODE = "600075"
MAX_PRICE = 400

DATA_FILE = "firstcry_cache.json"
DEBUG_SCREENSHOT = "debug_screenshot.png"

TARGET_URL = (
    "https://www.firstcry.com/hotwheels/5/0/113?sort=bestseller"
)

# If fewer than this many product cards are found, assume
# something went wrong rather than treating products as OOS.
MIN_EXPECTED_HITS = 20

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")


# ============================================================
# TELEGRAM
# ============================================================

def send_telegram_alert(message):
    print("Sending Telegram alert...")

    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        print("Telegram not configured, skipping.")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"

    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "Markdown",
        "disable_web_page_preview": False,
    }

    try:
        res = requests.post(
            url,
            json=payload,
            timeout=10
        )

        print(f"Telegram status: {res.status_code}")

    except Exception as e:
        print(f"Telegram error: {e}")


def send_telegram_photo(path, caption=""):
    print("Sending Telegram screenshot...")

    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        return

    if not os.path.exists(path):
        print("No screenshot file found to send.")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto"

    try:
        with open(path, "rb") as f:

            res = requests.post(
                url,
                data={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "caption": caption[:1024]
                },
                files={
                    "photo": f
                },
                timeout=20
            )

        print(f"Telegram photo status: {res.status_code}")

    except Exception as e:
        print(f"Telegram photo error: {e}")


# ============================================================
# CACHE
# ============================================================

def load_data():

    if os.path.exists(DATA_FILE):

        try:

            with open(DATA_FILE, "r") as f:
                return json.load(f)

        except Exception as e:

            print(f"Error loading cache file: {e}")

            return {}

    return {}


def save_data(data):

    with open(DATA_FILE, "w") as f:

        json.dump(
            data,
            f,
            indent=4,
            ensure_ascii=False
        )


# ============================================================
# STOCK STATUS
# ============================================================

def is_available(status):

    """
    Anything other than explicit Out of Stock
    counts as available.
    """

    return status != "Out of Stock"


# ============================================================
# PAGINATION
# ============================================================

def load_more_products(page, max_clicks=20):

    """
    Repeatedly clicks 'Show More Products'.

    Stops when:
    - Button disappears
    - Product count stops increasing
    - Maximum clicks reached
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

        print(
            f"Pagination step {i + 1}: "
            f"{cards_now} product-detail links"
        )

        if cards_now == last_count:
            break

        last_count = cards_now

        button = page.get_by_text(
            "Show More Products",
            exact=False
        )

        try:

            if button.count() == 0:
                break

            button.first.scroll_into_view_if_needed(
                timeout=5000
            )

            button.first.click(
                timeout=5000
            )

            page.wait_for_timeout(1800)

        except Exception as e:

            print(
                f"Stopped pagination: {e}"
            )

            break

    print(
        f"Pagination done after {i + 1} step(s)."
    )


# ============================================================
# PRODUCT EXTRACTION
# ============================================================

def extract_products_from_page(page):

    """
    Finds product cards using /product-detail links.

    The card is identified by walking up the DOM until an
    ancestor containing ADD TO CART is found.

    Returns raw card information for parsing.
    """

    raw_cards = page.evaluate(
        r"""
        () => {

            const out = [];

            const seenCards = new Set();

            const anchors = Array.from(
                document.querySelectorAll(
                    'a[href*="/product-detail"]'
                )
            );

            for (const a of anchors) {

                const href =
                    a.getAttribute('href') || '';

                const m = href.match(
                    /\/(\d+)\/product-detail/
                );

                if (!m)
                    continue;

                let node = a;
                let card = null;

                for (
                    let i = 0;
                    i < 10 && node;
                    i++
                ) {

                    node = node.parentElement;

                    if (!node)
                        break;

                    const t =
                        node.innerText || '';

                    if (
                        t.includes('ADD TO CART')
                    ) {

                        card = node;

                        break;
                    }
                }

                if (!card)
                    continue;

                if (seenCards.has(card))
                    continue;

                seenCards.add(card);

                const img =
                    card.querySelector(
                        'img[alt]'
                    );

                out.push({

                    id: m[1],

                    href: href,

                    imgAlt:
                        img
                            ? img.getAttribute('alt')
                            : '',

                    cardText:
                        card.innerText || ''

                });
            }

            return out;
        }
        """
    )

    return raw_cards


# ============================================================
# CONSTANTS / HELPERS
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


# ============================================================
# TITLE EXTRACTION
# ============================================================

def extract_title(raw, text):

    """
    Extract actual product title.

    First preference:
        image alt text

    If that is unusable:
        search card text while ignoring Club Cash,
        prices, ratings and UI labels.
    """

    img_alt = clean_text(
        raw.get("imgAlt", "")
    )

    # --------------------------------------------------------
    # Reject Club Cash as a title
    # --------------------------------------------------------

    if (
        img_alt
        and not is_club_cash_text(img_alt)
    ):

        # Don't accept pure numbers
        if not re.fullmatch(
            r"₹?\s*[\d,]+(?:\.\d+)?",
            img_alt
        ):

            return img_alt

    # --------------------------------------------------------
    # Fallback to card text
    # --------------------------------------------------------

    lines = [
        clean_text(x)
        for x in text.splitlines()
        if clean_text(x)
    ]

    for line in lines:

        if not line:
            continue

        # Club Cash
        if is_club_cash_text(line):
            continue

        # UI labels
        if line in UI_LABELS:
            continue

        # Ratings
        if re.search(
            r"\d+\s*Ratings?",
            line,
            re.I
        ):
            continue

        # Price
        if re.fullmatch(
            r"(₹|Rs\.?)?\s*[\d,]+(?:\.\d+)?",
            line,
            re.I
        ):
            continue

        # MRP / discount information
        if re.search(
            r"\bMRP\b|\bdiscount\b|\bclub\s*price\b",
            line,
            re.I
        ):
            continue

        # Stock information
        if re.search(
            r"\d+\s*(left|pieces?)\b",
            line,
            re.I
        ):
            continue

        return line

    return "Unknown product"


# ============================================================
# PRICE EXTRACTION
# ============================================================

def extract_price(text):

    """
    Extract the REAL product selling price.

    IMPORTANT:
    We intentionally do NOT use the first number after
    'Ratings)' because FirstCry currently contains things
    such as:

        Buy & Earn Club Cash upto : 26

    which previously caused ₹26 to be interpreted as the
    product price.

    Priority:

    1. ₹ / Rs price
    2. price-related line
    3. structured price-looking standalone value

    Club Cash values are explicitly ignored.
    """

    if not text:
        return None

    # --------------------------------------------------------
    # Remove Club Cash lines completely
    # --------------------------------------------------------

    filtered_lines = []

    for line in text.splitlines():

        line = clean_text(line)

        if not line:
            continue

        if is_club_cash_text(line):
            continue

        filtered_lines.append(line)

    filtered_text = "\n".join(
        filtered_lines
    )

    # --------------------------------------------------------
    # 1. Explicit ₹ prices
    # --------------------------------------------------------

    rupee_patterns = [

        r"₹\s*([\d,]+(?:\.\d+)?)",

        r"Rs\.?\s*([\d,]+(?:\.\d+)?)",

    ]

    for pattern in rupee_patterns:

        matches = re.findall(
            pattern,
            filtered_text,
            re.I
        )

        for value in matches:

            try:

                candidate = float(
                    value.replace(",", "")
                )

                # Ignore impossible prices
                if candidate >= 1:

                    return candidate

            except ValueError:

                continue

    # --------------------------------------------------------
    # 2. Look at lines containing price-related words
    # --------------------------------------------------------

    price_keywords = (
        "price",
        "selling price",
        "sale price",
        "deal price",
        "offer price",
    )

    for line in filtered_lines:

        lower = line.lower()

        if any(
            keyword in lower
            for keyword in price_keywords
        ):

            numbers = re.findall(
                r"[\d,]+(?:\.\d+)?",
                line
            )

            for value in numbers:

                try:

                    candidate = float(
                        value.replace(",", "")
                    )

                    if 50 <= candidate <= 10000:

                        return candidate

                except ValueError:

                    continue

    # --------------------------------------------------------
    # 3. Standalone price-looking numbers
    # --------------------------------------------------------

    for line in filtered_lines:

        line = line.strip()

        # Only accept a line that is JUST a number.
        if not re.fullmatch(
            r"[\d,]+(?:\.\d+)?",
            line
        ):
            continue

        try:

            candidate = float(
                line.replace(",", "")
            )

            # Hot Wheels pricing should not be ₹2,
            # ₹6, ₹12 etc.
            if 50 <= candidate <= 10000:

                return candidate

        except ValueError:

            continue

    return None


# ============================================================
# STATUS EXTRACTION
# ============================================================

def extract_status(text):

    if re.search(
        r"out\s*of\s*stock|notify\s*me",
        text,
        re.I
    ):

        return "Out of Stock"

    low_stock_match = re.search(
        r"(\d+)\s*(?:Left|left)\b",
        text
    )

    if low_stock_match:

        return (
            f"Low Stock "
            f"({low_stock_match.group(1)} left)"
        )

    return "In Stock"


# ============================================================
# PARSE PRODUCT CARD
# ============================================================

def parse_card(raw):

    text = raw.get(
        "cardText",
        ""
    ) or ""

    # --------------------------------------------------------
    # IMPORTANT:
    # Completely reject cards whose actual content is
    # Club Cash rather than a product.
    # --------------------------------------------------------

    if is_club_cash_text(text):

        # We DON'T immediately reject here because a real
        # product card can also contain Club Cash information.
        #
        # Instead, we remove Club Cash when extracting title
        # and price.
        pass

    title = extract_title(
        raw,
        text
    )

    price = extract_price(
        text
    )

    status = extract_status(
        text
    )

    # --------------------------------------------------------
    # Reject if title itself is Club Cash
    # --------------------------------------------------------

    if is_club_cash_text(title):

        print(
            f"Skipping Club Cash pseudo-product: "
            f"{title}"
        )

        return None

    # --------------------------------------------------------
    # Reject unknown products
    # --------------------------------------------------------

    if (
        not title
        or title == "Unknown product"
    ):

        print(
            "Skipping product with no valid title"
        )

        return None

    # --------------------------------------------------------
    # URL
    # --------------------------------------------------------

    url = raw["href"]

    if not url.startswith("http"):

        url = (
            "https://www.firstcry.com"
            + (
                url
                if url.startswith("/")
                else "/" + url
            )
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

                viewport={
                    "width": 1920,
                    "height": 1080
                },

                user_agent=(
                    "Mozilla/5.0 "
                    "(Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 "
                    "(KHTML, like Gecko) "
                    "Chrome/124.0.0.0 "
                    "Safari/537.36"
                ),

                extra_http_headers={
                    "Accept-Language":
                    "en-US,en;q=0.9"
                },
            )

            page = context.new_page()

            page.add_init_script(
                """
                Object.defineProperty(
                    navigator,
                    'webdriver',
                    {
                        get: () => undefined
                    }
                );
                """
            )

            # ------------------------------------------------
            # Pincode cookies
            # ------------------------------------------------

            context.add_cookies([

                {
                    "name": "pcode",
                    "value": PINCODE,
                    "domain": ".firstcry.com",
                    "path": "/"
                },

                {
                    "name": "location_pincode",
                    "value": PINCODE,
                    "domain": ".firstcry.com",
                    "path": "/"
                },

            ])

            # ------------------------------------------------
            # Homepage
            # ------------------------------------------------

            print(
                "Loading FirstCry homepage first..."
            )

            page.goto(
                "https://www.firstcry.com/",
                wait_until="domcontentloaded",
                timeout=60000
            )

            page.wait_for_timeout(
                2000
            )

            # ------------------------------------------------
            # Target category
            # ------------------------------------------------

            print(
                f"Navigating to {TARGET_URL}"
            )

            res = page.goto(
                TARGET_URL,
                wait_until="domcontentloaded",
                timeout=60000
            )

            diagnostics["status"] = (
                res.status
                if res
                else None
            )

            page.wait_for_timeout(
                3000
            )

            # ------------------------------------------------
            # Diagnostics
            # ------------------------------------------------

            diagnostics["final_url"] = page.url

            diagnostics["title"] = page.title()

            try:

                diagnostics["snippet"] = (
                    page.inner_text("body")[:600]
                )

            except Exception:

                diagnostics["snippet"] = ""

            page.screenshot(
                path=DEBUG_SCREENSHOT
            )

            # ------------------------------------------------
            # Load all products
            # ------------------------------------------------

            load_more_products(
                page
            )

            # ------------------------------------------------
            # Extract cards
            # ------------------------------------------------

            raw_cards = extract_products_from_page(
                page
            )

            print(
                f"Found {len(raw_cards)} "
                f"raw product cards after pagination."
            )

            # ------------------------------------------------
            # Parse cards
            # ------------------------------------------------

            for raw in raw_cards:

                parsed = parse_card(
                    raw
                )

                # Parser rejected card
                if parsed is None:
                    continue

                # No valid price
                if parsed["price"] is None:

                    print(
                        f"Skipping product with "
                        f"no valid price: "
                        f"{parsed['title']}"
                    )

                    continue

                # Price outside our tracking range
                if parsed["price"] > MAX_PRICE:

                    print(
                        f"Skipping over-budget product: "
                        f"{parsed['title']} "
                        f"₹{parsed['price']}"
                    )

                    continue

                # Reject suspiciously low values.
                # This protects against Club Cash and
                # other UI numbers.
                if parsed["price"] < 50:

                    print(
                        f"Skipping suspicious price: "
                        f"{parsed['title']} "
                        f"₹{parsed['price']}"
                    )

                    continue

                # ------------------------------------------------
                # Store valid product
                # ------------------------------------------------

                current_data[
                    parsed["id"]
                ] = {

                    "title":
                        parsed["title"],

                    "url":
                        parsed["url"],

                    "price":
                        parsed["price"],

                    "status":
                        parsed["status"],

                }

                print(
                    f"VALID PRODUCT: "
                    f"{parsed['title']} | "
                    f"₹{parsed['price']} | "
                    f"{parsed['status']}"
                )

            return (
                current_data,
                len(raw_cards),
                diagnostics
            )

        except Exception as e:

            print(
                f"Scraper error: {e}"
            )

            diagnostics["snippet"] = (
                f"Exception: {e}"
            )

            try:

                if page is not None:

                    page.screenshot(
                        path=DEBUG_SCREENSHOT
                    )

            except Exception:

                pass

            return (
                current_data,
                0,
                diagnostics
            )

        finally:

            if browser is not None:

                browser.close()


# ============================================================
# MAIN RUN
# ============================================================

def run():

    cache_exists = os.path.exists(
        DATA_FILE
    )

    old_data = load_data()

    current_data, raw_hits, diag = (
        fetch_products_via_browser()
    )

    prev_count = len(
        old_data
    )

    curr_count = len(
        current_data
    )

    # ========================================================
    # BROKEN SCRAPE PROTECTION
    # ========================================================

    if raw_hits < MIN_EXPECTED_HITS:

        msg = (

            f"⚠️ *FirstCry scrape looks broken* "
            f"({PINCODE})\n"

            f"-----------------------------------\n"

            f"Only found *{raw_hits}* "
            f"product card(s).\n"

            f"Landed on: "
            f"`{diag['final_url']}`\n"

            f"Page title: "
            f"{diag['title']}\n"

            f"HTTP status: "
            f"{diag['status']}\n\n"

            f"Text snippet:\n"
            f"```\n"
            f"{diag['snippet'][:400]}"
            f"\n```\n\n"

            f"Not touching the cache or sending "
            f"stock alerts this run."
        )

        send_telegram_alert(
            msg
        )

        send_telegram_photo(
            DEBUG_SCREENSHOT,
            caption=(
                f"Diagnostic screenshot "
                f"({PINCODE})"
            )
        )

        return

    # ========================================================
    # CHANGE TRACKING
    # ========================================================

    new_items = []

    restocked_items = []

    out_of_stock_items = []

    # ========================================================
    # EXISTING CACHE
    # ========================================================

    if cache_exists:

        # ----------------------------------------------------
        # New / restocked products
        # ----------------------------------------------------

        for pid, info in current_data.items():

            price_str = (
                f"₹{info['price']:.0f}"
                if info.get("price")
                else "N/A"
            )

            old_status = (
                old_data
                .get(pid, {})
                .get("status")
            )

            # New product
            if pid not in old_data:

                new_items.append(

                    f"• *{info['title']}* "
                    f"({price_str})\n"
                    f"  👉 [View Product]"
                    f"({info['url']})"

                )

            # Restocked
            elif (
                not is_available(old_status)
                and is_available(info["status"])
            ):

                restocked_items.append(

                    f"• *{info['title']}* "
                    f"({price_str})\n"
                    f"  ⚡ [Buy Now]"
                    f"({info['url']})"

                )

        # ----------------------------------------------------
        # Out of stock
        # ----------------------------------------------------

        for pid, info in old_data.items():

            current_status = (
                current_data
                .get(pid, {})
                .get("status")
            )

            if (
                pid not in current_data
                or not is_available(
                    current_status
                )
            ):

                if is_available(
                    info.get("status")
                ):

                    out_of_stock_items.append(

                        f"• *{info['title']}*\n"
                        f"  🔗 [Product Link]"
                        f"({info['url']})"

                    )

        # ====================================================
        # TELEGRAM UPDATE
        # ====================================================

        if (
            new_items
            or restocked_items
            or out_of_stock_items
        ):

            summary_msg = (

                f"📊 *FIRSTCRY STOCK UPDATE* "
                f"({PINCODE})\n"

                f"-----------------------------------\n"

                f"🔍 *Raw Server Hits:* "
                f"{raw_hits} items located\n"

                f"📦 *Previously Tracked:* "
                f"{prev_count} items\n"

                f"📦 *Currently Tracked:* "
                f"{curr_count} items "
                f"(< ₹{MAX_PRICE})\n\n"

            )

            # ------------------------------------------------
            # New
            # ------------------------------------------------

            if new_items:

                summary_msg += (

                    f"🔥 *NEW ADDITIONS "
                    f"({len(new_items)}):*\n"

                    + "\n\n".join(
                        new_items
                    )

                    + "\n\n"

                )

            # ------------------------------------------------
            # Restocked
            # ------------------------------------------------

            if restocked_items:

                summary_msg += (

                    f"⚡ *BACK IN STOCK "
                    f"({len(restocked_items)}):*\n"

                    + "\n\n".join(
                        restocked_items
                    )

                    + "\n\n"

                )

            # ------------------------------------------------
            # OOS
            # ------------------------------------------------

            if out_of_stock_items:

                summary_msg += (

                    f"⚠️ *WENT OUT OF STOCK "
                    f"({len(out_of_stock_items)}):*\n"

                    + "\n\n".join(
                        out_of_stock_items
                    )

                )

            send_telegram_alert(
                summary_msg
            )

        else:

            send_telegram_alert(

                f"✅ *FirstCry Check Completed* "
                f"({PINCODE})\n\n"

                f"• *Raw Server Hits:* "
                f"{raw_hits} items located\n"

                f"• *Previous Count:* "
                f"{prev_count} items\n"

                f"• *Current Filtered Count:* "
                f"{curr_count} items "
                f"(< ₹{MAX_PRICE})\n"

                f"• *Status:* "
                f"No stock changes detected."

            )

    # ========================================================
    # FIRST RUN
    # ========================================================

    else:

        send_telegram_alert(

            f"🚀 *FirstCry Tracker Initialized!*\n\n"

            f"Located *{raw_hits}* raw items "
            f"on page.\n"

            f"Now monitoring *{curr_count}* "
            f"actual products "
            f"(< ₹{MAX_PRICE}) "
            f"for Pincode `{PINCODE}`."

        )

    # ========================================================
    # SAVE CLEAN CACHE
    # ========================================================

    if current_data:

        save_data(
            current_data
        )


# ============================================================
# START
# ============================================================

if __name__ == "__main__":

    run()
