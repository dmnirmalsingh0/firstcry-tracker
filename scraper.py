import os
import json
import time
import requests
from playwright.sync_api import sync_playwright

PINCODE = "600075"
CATEGORY_URL = "https://www.firstcry.com/hotwheels/5/0/113?sort=bestseller&q=as_hotwheels&asid=53241#sort=bestseller&cat=5&pcode=600075&index=undefined&excludeOutOfStock=true&prices=p0,p1,p2"
DATA_FILE = "firstcry_cache.json"

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

def send_telegram_alert(message):
    print(f"Attempting to send Telegram message... Token: {bool(TELEGRAM_TOKEN)}, Chat ID: {bool(TELEGRAM_CHAT_ID)}")
    if TELEGRAM_TOKEN and TELEGRAM_CHAT_ID:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        payload = {
            "chat_id": TELEGRAM_CHAT_ID, 
            "text": message, 
            "parse_mode": "Markdown",
            "disable_web_page_preview": False
        }
        try:
            response = requests.post(url, json=payload, timeout=10)
            print(f"Telegram API Response Status: {response.status_code}")
        except Exception as e:
            print(f"Telegram exception error: {e}")
    else:
        print("ERROR: TELEGRAM_TOKEN or TELEGRAM_CHAT_ID repository secrets are missing!")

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

def run():
    cache_exists = os.path.exists(DATA_FILE)
    old_data = load_data()
    current_data = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-blink-features=AutomationControlled"
            ]
        )
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            viewport={"width": 1366, "height": 768}
        )
        page = context.new_page()

        try:
            print("Navigating to Hot Wheels target page...")
            page.goto(CATEGORY_URL, wait_until="networkidle", timeout=90000)
            time.sleep(5)

            # Apply Pincode if modal or prompt appears
            try:
                pincode_btn = page.query_selector("#pincode_div, .pincode-txt, #pincode")
                if pincode_btn:
                    pincode_btn.click()
                    time.sleep(2)
                    page.fill("#pin_code_popup, input[placeholder*='pincode']", PINCODE)
                    page.keyboard.press("Enter")
                    time.sleep(3)
            except Exception as pe:
                print(f"Pincode entry skipped/not needed: {pe}")

            # Progressive page scroll for lazy loading items
            print("Scrolling to lazy-load products...")
            for i in range(8):
                page.evaluate(f"window.scrollTo(0, {(i + 1) * 800})")
                time.sleep(1.5)

            # Parse target product containers
            items = page.query_selector_all(".list-block, .prod-profile, .bw-pcard, div[class*='product-'], div[class*='prod-']")
            print(f"Raw product elements located: {len(items)}")

            for item in items:
                title_elem = item.query_selector(".title-txt, .prod-name, a.R14_B, a[title]")
                link_elem = item.query_selector("a[href*='/product/'], a[href*='hot-wheels']") or item.query_selector("a")
                
                if title_elem and link_elem:
                    title = title_elem.inner_text().strip() or title_elem.get_attribute("title")
                    url = link_elem.get_attribute("href")
                    
                    if url:
                        if not url.startswith("http"):
                            url = "https:" + url if url.startswith("//") else "https://www.firstcry.com" + url
                        
                        product_id = url.split("?")[0].rstrip("/").split("/")[-1]
                        status = "Out of Stock" if "out of stock" in item.inner_text().lower() else "In Stock"

                        if title and product_id and product_id not in current_data:
                            current_data[product_id] = {
                                "title": title,
                                "url": url,
                                "status": status
                            }

        except Exception as e:
            print(f"Scraping exception: {e}")
        finally:
            browser.close()

    print(f"Total valid products tracked in this run: {len(current_data)}")

    # State comparison & notification trigger
    has_changes = False

    if cache_exists:
        # Check for NEW additions
        for pid, info in current_data.items():
            if pid not in old_data:
                has_changes = True
                msg = f"🔥 *NEW HOT WHEELS ADDITION!* ({PINCODE})\n\n*{info['title']}*\n\n👉 [Click Here to View Product]({info['url']})"
                send_telegram_alert(msg)
            elif old_data.get(pid, {}).get("status") == "Out of Stock" and info["status"] == "In Stock":
                has_changes = True
                msg = f"⚡ *BACK IN STOCK!* ({PINCODE})\n\n*{info['title']}*\n\n👉 [Buy Now]({info['url']})"
                send_telegram_alert(msg)

        # Check for items that went OUT OF STOCK or removed
        for pid, info in old_data.items():
            if pid not in current_data or current_data[pid]["status"] == "Out of Stock":
                if info.get("status") == "In Stock":
                    has_changes = True
                    msg = f"⚠️ *WENT OUT OF STOCK!* ({PINCODE})\n\n*{info['title']}*\n\n🔗 [Product Link]({info['url']})"
                    send_telegram_alert(msg)

        # Send heartbeat alert if no status changes occurred
        if not has_changes:
            send_telegram_alert(f"✅ *FirstCry Check Completed* ({PINCODE})\n\nNo status changes detected. Currently tracking *{len(current_data)}* items.")
    else:
        # Initial workflow setup notification
        send_telegram_alert(f"🚀 *FirstCry Tracker Initialized!*\n\nNow monitoring *{len(current_data)}* items for Pincode `{PINCODE}`.")

    # Save current snapshot to cache file
    save_data(current_data)

if __name__ == "__main__":
    run()
