import os
import json
import time
import requests

PINCODE = "600075"
DATA_FILE = "firstcry_cache.json"

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

def send_telegram_alert(message):
    print(f"Sending Telegram alert...")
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

def fetch_products():
    """Fetch product catalog directly via FirstCry search request headers"""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://www.firstcry.com/",
        "Cookie": f"pcode={PINCODE}; location_pincode={PINCODE}"
    }

    # FirstCry backend search catalog endpoint
    api_url = "https://www.firstcry.com/api/v1/search/products"
    params = {
        "q": "as_hotwheels",
        "asid": "53241",
        "cat": "5",
        "sort": "bestseller",
        "pcode": PINCODE,
        "excludeOutOfStock": "true",
        "start": 0,
        "limit": 150
    }

    current_data = {}

    try:
        response = requests.get(api_url, headers=headers, params=params, timeout=15)
        print(f"API Response Code: {response.status_code}")

        if response.status_code == 200:
            data = response.json()
            products = data.get("products", []) or data.get("data", {}).get("products", [])

            for prod in products:
                prod_id = str(prod.get("id") or prod.get("prodId"))
                title = prod.get("name") or prod.get("title")
                prod_url = prod.get("url") or prod.get("productUrl")

                if prod_url and not prod_url.startswith("http"):
                    prod_url = "https://www.firstcry.com" + prod_url

                status = "In Stock" if prod.get("isAvailable", True) else "Out of Stock"

                if prod_id and title:
                    current_data[prod_id] = {
                        "title": title,
                        "url": prod_url,
                        "status": status
                    }

    except Exception as e:
        print(f"Direct API call failed: {e}")

    # Fallback to BeautifulSoup / HTML parsing if API endpoint returns alternative format
    if not current_data:
        print("Falling back to web session fetch...")
        session = requests.Session()
        session.headers.update(headers)
        html_url = f"https://www.firstcry.com/hotwheels/5/0/113?sort=bestseller&q=as_hotwheels&asid=53241&pcode={PINCODE}"
        res = session.get(html_url, timeout=15)
        
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(res.text, "html.parser")
        cards = soup.select(".list-block, .prod-profile, div[pid]")
        
        for card in cards:
            pid = card.get("pid") or card.get("id")
            title_tag = card.select_one(".title-txt, .prod-name, a[title]")
            link_tag = card.select_one("a[href]")
            
            if title_tag and link_tag:
                title = title_tag.text.strip()
                url = link_tag['href']
                if not url.startswith("http"):
                    url = "https://www.firstcry.com" + url
                
                if pid and title:
                    current_data[pid] = {
                        "title": title,
                        "url": url,
                        "status": "In Stock"
                    }

    return current_data

def run():
    cache_exists = os.path.exists(DATA_FILE)
    old_data = load_data()
    current_data = fetch_products()

    print(f"Total items parsed: {len(current_data)}")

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

        # Check for items that went OUT OF STOCK
        for pid, info in old_data.items():
            if pid not in current_data or current_data[pid]["status"] == "Out of Stock":
                if info.get("status") == "In Stock":
                    has_changes = True
                    msg = f"⚠️ *WENT OUT OF STOCK!* ({PINCODE})\n\n*{info['title']}*\n\n🔗 [Product Link]({info['url']})"
                    send_telegram_alert(msg)

        if not has_changes:
            send_telegram_alert(f"✅ *FirstCry Check Completed* ({PINCODE})\n\nNo status changes detected. Currently tracking *{len(current_data)}* items.")
    else:
        send_telegram_alert(f"🚀 *FirstCry Tracker Initialized!*\n\nNow monitoring *{len(current_data)}* items for Pincode `{PINCODE}`.")

    save_data(current_data)

if __name__ == "__main__":
    run()
