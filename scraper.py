import os
import re
import json
import time
import requests
from playwright.sync_api import sync_playwright

PINCODE = "600075"
MAX_PRICE = 1000
DATA_FILE = "firstcry_cache.json"
DEBUG_SCREENSHOT = "debug_screenshot.png"
TARGET_URL = "https://www.firstcry.com/hotwheels/5/0/113?sort=bestseller"

# The category has 300+ items. If we ever see fewer than this many product
# cards, something upstream broke (block page, captcha, changed markup) --
# treat it as a failed run, not as "everything went out of stock".
MIN_EXPECTED_HITS = 20

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")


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
        res = requests.post(url, json=payload, timeout=10)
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
                data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption[:1024]},
                files={"photo": f},
                timeout=20,
            )
        print(f"Telegram photo status: {res.status_code}")
    except Exception as e:
        print(f"Telegram photo error: {e}")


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
        json.dump(data, f, indent=4)


def is_available(status):
    """Anything other than an explicit Out of Stock counts as available,
    so 'Low Stock (2 left)' still counts as in-stock for diffing purposes."""
    return status != "Out of Stock"


def load_more_products(page, max_clicks=20):
    """Repeatedly clicks 'Show More Products' until it disappears or the
    number of product-detail links on the page stops growing. Without this,
    only the first ~20 items of the 300+ item category ever get seen."""
    last_count = -1
    i = 0
    for i in range(max_clicks):
        cards_now = page.evaluate(
            r"""document.querySelectorAll('a[href*="/product-detail"]').length"""
        )
        if cards_now == last_count:
            break
        last_count = cards_now

        button = page.get_by_text("Show More Products", exact=False)
        try:
            if button.count() == 0:
                break
            button.first.scroll_into_view_if_needed(timeout=5000)
            button.first.click(timeout=5000)
            page.wait_for_timeout(1800)
        except Exception as e:
            print(f"Stopped paginating: {e}")
            break
    print(f"Pagination done after {i + 1} step(s).")


def extract_products_from_page(page):
    """
    Finds product cards by anchoring on links containing '/product-detail'
    (a stable URL pattern confirmed on the live site) and walking up the DOM
    to the nearest ancestor that also contains an 'ADD TO CART' button.
    This survives FirstCry changing CSS class names -- which is almost
    certainly why the old selectors (.bw-pcard, .prod-profile, etc.) were
    matching close to nothing. Cards are deduped by DOM node, so the extra
    '/product-detail' links used for color/size variants inside the same
    card don't get counted as separate products.
    """
    raw_cards = page.evaluate(
        r"""
        () => {
            const out = [];
            const seenCards = new Set();
            const anchors = Array.from(document.querySelectorAll('a[href*="/product-detail"]'));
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


PRICE_RE = re.compile(r"[\d][\d,]*\.?\d*")
UI_LABELS = (
    "Added to Cart", "Shortlisted", "Already Viewed", "New", "Bestseller",
    "INTERNATIONAL", "ADD TO CART", "Shortlist",
)


def parse_card(raw):
    text = raw.get("cardText", "") or ""

    title = (raw.get("imgAlt") or "").strip()
    if not title:
        for line in text.split("\n"):
            line = line.strip()
            if line and line not in UI_LABELS:
                title = line
                break

    # Price sits between "(N Ratings)" and "Club Price"; grabbing the first
    # number in that zone gets the shown price rather than the struck-through
    # original price or the discount percentage.
    price = None
    parts = re.split(r"Ratings\)", text, maxsplit=1)
    zone = parts[1] if len(parts) > 1 else text
    zone = zone.split("Club Price")[0]
    nums = PRICE_RE.findall(zone)
    if nums:
        try:
            price = float(nums[0].replace(",", ""))
        except ValueError:
            price = None

    low_stock_match = re.search(r"(\d+)\s*Left\b", text)
    if re.search(r"out of stock|notify me", text, re.I):
        status = "Out of Stock"
    elif low_stock_match:
        status = f"Low Stock ({low_stock_match.group(1)} left)"
    else:
        status = "In Stock"

    url = raw["href"]
    if not url.startswith("http"):
        url = "https://www.firstcry.com" + (url if url.startswith("/") else "/" + url)

    return {
        "id": raw["id"],
        "title": title or "Unknown product",
        "url": url,
        "price": price,
        "status": status,
    }


def fetch_products_via_browser():
    current_data = {}
    diagnostics = {"final_url": "", "title": "", "snippet": "", "status": None}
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
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                ),
                extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
            )
            page = context.new_page()
            page.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )

            # NOTE: 'pcode' / 'location_pincode' are a guess at FirstCry's cookie
            # names, carried over from the original script. Not verified against
            # real network traffic -- if pincode-specific results matter, check
            # DevTools > Application > Cookies after manually setting a pincode
            # on the live site to confirm the real names.
            context.add_cookies([
                {"name": "pcode", "value": PINCODE, "domain": ".firstcry.com", "path": "/"},
                {"name": "location_pincode", "value": PINCODE, "domain": ".firstcry.com", "path": "/"},
            ])

            print("Loading FirstCry homepage first...")
            page.goto("https://www.firstcry.com/", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(2000)

            print(f"Navigating to {TARGET_URL}")
            res = page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=60000)
            diagnostics["status"] = res.status if res else None
            page.wait_for_timeout(3000)

            # Capture diagnostics unconditionally, before deciding anything,
            # so we always know what page we actually landed on.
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
                if parsed["price"] is not None and parsed["price"] <= MAX_PRICE:
                    current_data[parsed["id"]] = {
                        "title": parsed["title"],
                        "url": parsed["url"],
                        "price": parsed["price"],
                        "status": parsed["status"],
                    }

            return current_data, len(raw_cards), diagnostics

        except Exception as e:
            print(f"Scraper error: {e}")
            diagnostics["snippet"] = f"Exception: {e}"
            try:
                if page is not None:
                    page.screenshot(path=DEBUG_SCREENSHOT)
            except Exception:
                pass
            return current_data, 0, diagnostics
        finally:
            if browser is not None:
                browser.close()


def run():
    cache_exists = os.path.exists(DATA_FILE)
    old_data = load_data()
    current_data, raw_hits, diag = fetch_products_via_browser()

    prev_count = len(old_data)
    curr_count = len(current_data)

    if raw_hits < MIN_EXPECTED_HITS:
        msg = (
            f"⚠️ *FirstCry scrape looks broken* ({PINCODE})\n"
            f"-----------------------------------\n"
            f"Only found *{raw_hits}* product card(s) -- category normally has 300+.\n"
            f"Landed on: `{diag['final_url']}`\n"
            f"Page title: {diag['title']}\n"
            f"HTTP status: {diag['status']}\n\n"
            f"Text snippet:\n```\n{diag['snippet'][:400]}\n```\n\n"
            f"Not touching the cache or sending stock alerts this run -- "
            f"check the attached screenshot to see what Playwright actually loaded."
        )
        send_telegram_alert(msg)
        send_telegram_photo(DEBUG_SCREENSHOT, caption=f"Diagnostic screenshot ({PINCODE})")
        return

    new_items = []
    restocked_items = []
    out_of_stock_items = []

    if cache_exists:
        for pid, info in current_data.items():
            price_str = f"₹{info['price']:.0f}" if info.get("price") else "N/A"
            old_status = old_data.get(pid, {}).get("status")
            if pid not in old_data:
                new_items.append(f"• *{info['title']}* ({price_str})\n  👉 [View Product]({info['url']})")
            elif not is_available(old_status) and is_available(info["status"]):
                restocked_items.append(f"• *{info['title']}* ({price_str})\n  ⚡ [Buy Now]({info['url']})")

        for pid, info in old_data.items():
            current_status = current_data.get(pid, {}).get("status")
            if pid not in current_data or not is_available(current_status):
                if is_available(info.get("status")):
                    out_of_stock_items.append(f"• *{info['title']}*\n  🔗 [Product Link]({info['url']})")

        if new_items or restocked_items or out_of_stock_items:
            summary_msg = (
                f"📊 *FIRSTCRY STOCK UPDATE* ({PINCODE})\n"
                f"-----------------------------------\n"
                f"🔍 *Raw Server Hits:* {raw_hits} items located\n"
                f"📦 *Previously Tracked:* {prev_count} items\n"
                f"📦 *Currently Tracked:* {curr_count} items (< ₹{MAX_PRICE})\n\n"
            )
            if new_items:
                summary_msg += f"🔥 *NEW ADDITIONS ({len(new_items)}):*\n" + "\n\n".join(new_items) + "\n\n"
            if restocked_items:
                summary_msg += f"⚡ *BACK IN STOCK ({len(restocked_items)}):*\n" + "\n\n".join(restocked_items) + "\n\n"
            if out_of_stock_items:
                summary_msg += f"⚠️ *WENT OUT OF STOCK ({len(out_of_stock_items)}):*\n" + "\n\n".join(out_of_stock_items)
            send_telegram_alert(summary_msg)
        else:
            send_telegram_alert(
                f"✅ *FirstCry Check Completed* ({PINCODE})\n\n"
                f"• *Raw Server Hits:* {raw_hits} items located\n"
                f"• *Previous Count:* {prev_count} items\n"
                f"• *Current Filtered Count:* {curr_count} items (< ₹{MAX_PRICE})\n"
                f"• *Status:* No stock changes detected."
            )
    else:
        send_telegram_alert(
            f"🚀 *FirstCry Tracker Initialized!*\n\n"
            f"Located *{raw_hits}* raw items on page.\n"
            f"Now monitoring *{curr_count}* items (< ₹{MAX_PRICE}) for Pincode `{PINCODE}`."
        )

    if current_data:
        save_data(current_data)


if __name__ == "__main__":
    run()
