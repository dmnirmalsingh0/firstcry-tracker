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
    if TELEGRAM_TOKEN and TELEGRAM_CHAT_ID:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        payload = {
            "chat_id": TELEGRAM_CHAT_ID, 
            "text": message, 
            "parse_mode": "Markdown",
            "disable_web_page_preview": False
        }
        try:
            requests.post(url, json=payload, timeout=10)
        except Exception as e:
            print(f"Telegram error: {e}")

def load_data():
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r") as f:
            return json.load(f)
    return {}

def save_data(data):
    with open(DATA_FILE, "w") as f:
        json.dump(data, f, indent=4)

def run():
    old_data = load_data()
    current_data = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")
        page = context.new_page()

        try:
            # Step 1: Open FirstCry home and set pincode 600075
            page.goto("https://www.firstcry.com", wait_until="domcontentloaded", timeout=60000)
            time.sleep(2)

            pincode_btn = page.query_selector("#pincode_div, .pincode-txt, #pincode")
            if pincode_btn:
                pincode_btn.click()
                time.sleep(1)
                page.fill("#pin_code_popup, input[placeholder*='pincode']", PINCODE)
                page.keyboard.press("Enter")
                time.sleep(2)

            # Step 2: Open target Hot Wheels URL
            page.goto(CATEGORY_URL, wait_until="domcontentloaded", timeout=60000)
            time.sleep(4)

            # Auto-scroll to trigger lazy loading and load all items
            for _ in range(5):
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                time.sleep(1.5)

            # Step 3: Parse all item cards on the page
            items = page.query_selector_all(".list-block, .prod-profile, .bw-pcard")

            for item in items:
                title_elem = item.query_selector(".title-txt, .prod-name, a.R14_B")
                link_elem = item.query_selector("a")
                
                if title_elem and link_elem:
                    title = title_elem.inner_text().strip()
                    url = link_elem.get_attribute("href")
                    if url and not url.startswith("http"):
                        url = "https:" + url if url.startswith("//") else "https://www.firstcry.com" + url
                    
                    product_id = url.split("?")[0].split("/")[-1]
                    status = "Out of Stock" if "out of stock" in item.inner_text().lower() else "In Stock"

                    if title and product_id:
                        current_data[product_id] = {
                            "title": title, 
                            "url": url, 
                            "status": status
                        }

        except Exception as e:
            print(f"Scraping error: {e}")
        finally:
            browser.close()

    # Step 4: Compare states and trigger notifications
    has_changes = False

    if old_data:
        # Check for NEW additions
        for pid, info in current_data.items():
            if pid not in old_data:
                has_changes = True
                msg = f"🔥 *NEW HOT WHEELS ADDITION!* ({PINCODE})\n\n*{info['title']}*\n\n👉 [Click Here to View Product]({info['url']})"
                send_telegram_alert(msg)
            elif old_data[pid]["status"] == "Out of Stock" and info["status"] == "In Stock":
                has_changes = True
                msg = f"⚡ *BACK IN STOCK!* ({PINCODE})\n\n*{info['title']}*\n\n👉 [Buy Now]({info['url']})"
                send_telegram_alert(msg)

        # Check for items that went OUT OF STOCK or removed
        for pid, info in old_data.items():
            if pid not in current_data or current_data[pid]["status"] == "Out of Stock":
                if info["status"] == "In Stock":
                    has_changes = True
                    msg = f"⚠️ *WENT OUT OF STOCK!* ({PINCODE})\n\n*{info['title']}*\n\n🔗 [Product Link]({info['url']})"
                    send_telegram_alert(msg)

        # Send heartbeat notification if no additions/stock changes were detected
        if not has_changes:
            send_telegram_alert(f"✅ *FirstCry Check Completed* ({PINCODE})\n\nNo status changes detected. Currently tracking *{len(current_data)}* items.")
    else:
        # Initial run notification
        send_telegram_alert(f"🚀 *FirstCry Tracker Initialized!*\n\nNow monitoring *{len(current_data)}* items for Pincode `{PINCODE}`.")

    # Save current snapshot for future comparison
    save_data(current_data)

if __name__ == "__main__":
    run()
