import os
import json
import time
import requests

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

def fetch_products():
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://www.firstcry.com/",
        "Cookie": f"pcode={PINCODE}; location_pincode={PINCODE}"
    }

    current_data = {}
    limit = 100
    
    # Fetch across 2 pages to gather up to 200 products
    for start in [0, 100]:
        api_url = "https://www.firstcry.com/api/v1/search/products"
        params = {
            "q": "as_hotwheels",
            "asid": "53241",
            "cat": "5",
            "sort": "bestseller",
            "pcode": PINCODE,
            "excludeOutOfStock": "true",
            "start": start,
            "limit": limit
        }

        try:
            response = requests.get(api_url, headers=headers, params=params, timeout=15)
            print(f"API Response (start={start}): {response.status_code}")

            if response.status_code == 200:
                data = response.json()
                products = data.get("products", []) or data.get("data", {}).get("products", [])

                for prod in products:
                    prod_id = str(prod.get("id") or prod.get("prodId"))
                    title = prod.get("name") or prod.get("title")
                    prod_url = prod.get("url") or prod.get("productUrl")
                    
                    # Extract product price
                    price = float(prod.get("finalPrice") or prod.get("price") or prod.get("clubPrice") or 0)

                    # Filter for items strictly under ₹1,000
                    if price > MAX_PRICE:
                        continue

                    if prod_url and not prod_url.startswith("http"):
                        prod_url = "https://www.firstcry.com" + prod_url

                    status = "In Stock" if prod.get("isAvailable", True) else "Out of Stock"

                    if prod_id and title:
                        current_data[prod_id] = {
                            "title": title,
                            "url": prod_url,
                            "price": price,
                            "status": status
                        }
        except Exception as e:
            print(f"Error fetching page at start={start}: {e}")

    return current_data

def run():
    cache_exists = os.path.exists(DATA_FILE)
    old_data = load_data()
    current_data = fetch_products()

    prev_count = len(old_data)
    curr_count = len(current_data)

    print(f"Previous tracked items: {prev_count} | Currently tracked items: {curr_count}")

    new_items = []
    restocked_items = []
    out_of_stock_items = []

    if cache_exists:
        # Check for NEW additions & RESTOCKS
        for pid, info in current_data.items():
            price_str = f"₹{info['price']:.0f}" if info.get('price') else "N/A"
            if pid not in old_data:
                new_items.append(f"• *{info['title']}* ({price_str})\n  👉 [View Product]({info['url']})")
            elif old_data.get(pid, {}).get("status") == "Out of Stock" and info["status"] == "In Stock":
                restocked_items.append(f"• *{info['title']}* ({price_str})\n  ⚡ [Buy Now]({info['url']})")

        # Check for items that went OUT OF STOCK
        for pid, info in old_data.items():
            if pid not in current_data or current_data[pid]["status"] == "Out of Stock":
                if info.get("status") == "In Stock":
                    out_of_stock_items.append(f"• *{info['title']}*\n  🔗 [Product Link]({info['url']})")

        # Build detailed analytics message
        if new_items or restocked_items or out_of_stock_items:
            summary_msg = (
                f"📊 *FIRSTCRY STOCK UPDATE* ({PINCODE})\n"
                f"-----------------------------------\n"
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
                f"• *Previous Count:* {prev_count} items\n"
                f"• *Current Count:* {curr_count} items (< ₹{MAX_PRICE})\n"
                f"• *Status:* No stock changes detected."
            )
    else:
        # Initial run setup message
        send_telegram_alert(
            f"🚀 *FirstCry Tracker Initialized!*\n\n"
            f"Now monitoring *{curr_count}* Hot Wheels items (< ₹{MAX_PRICE}) for Pincode `{PINCODE}`."
        )

    # Save current snapshot to cache file
    save_data(current_data)

if __name__ == "__main__":
    run()
