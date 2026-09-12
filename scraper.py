import os
import json
import time
import requests
from playwright.sync_api import sync_playwright

PINCODE = "600075"
MAX_PRICE = 1000
DATA_FILE = "firstcry_cache.json"

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

def send_telegram_alert(message):
    print("Sending Telegram alert...")
    if TELEGRAM_TOKEN and TELEGRAM_CHAT_ID:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        payload = {
            "chat_id": TELEGRAM_CHAT_ID, 
            "text": message, 
            "parse_mode": "Markdown",
            "disable_web_page_preview": False
        }
        try:
            res = requests.post(url, json=payload, timeout=10)
            print(f"Telegram status: {res.status_code}")
        except Exception as e:
            print(f"Telegram error: {e}")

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

def fetch_products_via_browser():
    current_data = {}
    total_hits_count = 0
    status_code_logged = "N/A"

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-blink-features=AutomationControlled"]
        )
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            viewport={"width": 1366, "height": 768}
        )
        page = context.new_page()

        # Intercept background API network calls made by FirstCry
        def handle_response(response):
            nonlocal total_hits_count, status_code_logged
            if "search" in response.url or "products" in response.url:
                status_code_logged = response.status
                try:
                    json_data = response.json()
                    products = json_data.get("products", []) or json_data.get("data", {}).get("products", [])
                    if products:
                        total_hits_count += len(products)
                        for prod in products:
                            prod_id = str(prod.get("id") or prod.get("prodId"))
                            title = prod.get("name") or prod.get("title")
                            prod_url = prod.get("url") or prod.get("productUrl")
                            price = float(prod.get("finalPrice") or prod.get("price") or prod.get("clubPrice") or 0)

                            if price <= MAX_PRICE and prod_id and title:
                                if prod_url and not prod_url.startswith("http"):
                                    prod_url = "https://www.firstcry.com" + prod_url
                                
                                current_data[prod_id] = {
                                    "title": title,
                                    "url": prod_url,
                                    "price": price,
                                    "status": "In Stock" if prod.get("isAvailable", True) else "Out of Stock"
                                }
                except Exception:
                    pass

        page.on("response", handle_response)

        try:
            # Set pincode cookie directly before navigating
            context.add_cookies([
                {"name": "pcode", "value": PINCODE, "domain": ".firstcry.com", "path": "/"},
                {"name": "location_pincode", "value": PINCODE, "domain": ".firstcry.com", "path": "/"}
            ])

            # Navigate to target page
            target_url = f"https://www.firstcry.com/hotwheels/5/0/113?sort=bestseller&q=as_hotwheels&asid=53241#sort=bestseller&cat=5&pcode={PINCODE}&excludeOutOfStock=true"
            page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
            time.sleep(5)

            # Auto-scroll to trigger lazy-loaded product requests
            for i in range(5):
                page.evaluate(f"window.scrollTo(0, {(i + 1) * 800})")
                time.sleep(1.5)

            # Fallback DOM parser if network interception captured 0 products
            if not current_data:
                items = page.query_selector_all(".list-block, .prod-profile, .bw-pcard, div[class*='product-']")
                total_hits_count = max(total_hits_count, len(items))
                for item in items:
                    title_elem = item.query_selector(".title-txt, .prod-name, a.R14_B, a[title]")
                    link_elem = item.query_selector("a[href*='/product/'], a[href*='hot-wheels']") or item.query_selector("a")
                    
                    if title_elem and link_elem:
                        title = title_elem.inner_text().strip() or title_elem.get_attribute("title")
                        url = link_elem.get_attribute("href")
                        if url:
                            if not url.startswith("http"):
                                url = "https:" + url if url.startswith("//") else "https://www.firstcry.com" + url
                            prod_id = url.split("?")[0].rstrip("/").split("/")[-1]
                            current_data[prod_id] = {
                                "title": title,
                                "url": url,
                                "price": 0,
                                "status": "In Stock"
                            }
        except Exception as e:
            print(f"Browser navigation error: {e}")
        finally:
            browser.close()

    return current_data, total_hits_count, status_code_logged

def run():
    cache_exists = os.path.exists(DATA_FILE)
    old_data = load_data()
    current_data, raw_hits, response_code = fetch_products_via_browser()

    prev_count = len(old_data)
    curr_count = len(current_data)

    new_items = []
    restocked_items = []
    out_of_stock_items = []

    if cache_exists:
        for pid, info in current_data.items():
            price_str = f"₹{info['price']:.0f}" if info.get('price') else "N/A"
            if pid not in old_data:
                new_items.append(f"• *{info['title']}* ({price_str})\n  👉 [View Product]({info['url']})")
            elif old_data.get(pid, {}).get("status") == "Out of Stock" and info["status"] == "In Stock":
                restocked_items.append(f"• *{info['title']}* ({price_str})\n  ⚡ [Buy Now]({info['url']})")

        for pid, info in old_data.items():
            if pid not in current_data or current_data[pid]["status"] == "Out of Stock":
                if info.get("status") == "In Stock":
                    out_of_stock_items.append(f"• *{info['title']}*\n  🔗 [Product Link]({info['url']})")

        if new_items or restocked_items or out_of_stock_items:
            summary_msg = (
                f"📊 *FIRSTCRY STOCK UPDATE* ({PINCODE})\n"
                f"-----------------------------------\n"
                f"🔍 *Raw Server Hits:* {raw_hits} products found\n"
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
                f"• *Raw Server Hits:* {raw_hits} products located\n"
                f"• *HTTP Response Code:* {response_code}\n"
                f"• *Previous Count:* {prev_count} items\n"
                f"• *Current Filtered Count:* {curr_count} items (< ₹{MAX_PRICE})\n"
                f"• *Status:* No stock changes detected."
            )
    else:
        send_telegram_alert(
            f"🚀 *FirstCry Tracker Initialized!*\n\n"
            f"Located *{raw_hits}* total raw items.\n"
            f"Now monitoring *{curr_count}* items (< ₹{MAX_PRICE}) for Pincode `{PINCODE}`."
        )

    # Save current snapshot to cache file if items were found
    if current_data:
        save_data(current_data)

if __name__ == "__main__":
    run()
