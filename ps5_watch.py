#!/usr/bin/env python3
"""
PS5 (disc edition) stock watcher for Italian stores -> Telegram alert.

Checks each product page in PRODUCTS. When a product is in stock and its
price is <= MAX_PRICE, sends a Telegram message with the buy link.
It alerts once when a product becomes available, not on every run.

Environment variables:
  TELEGRAM_BOT_TOKEN   token from @BotFather
  TELEGRAM_CHAT_ID     chat id(s) to notify, comma separated
  MAX_PRICE            optional, default 750 (euro)

Usage:
  python ps5_watch.py          one check
  python ps5_watch.py --loop 55   check every 4 minutes for 55 minutes
  python ps5_watch.py --test   check all stores and send a status report
                               to Telegram (to verify everything works)
"""

import json
import os
import re
import sys
import time
from html import unescape
from pathlib import Path

try:
    from curl_cffi import requests as http  # looks like a real Chrome browser
    IMPERSONATE = {"impersonate": "chrome"}
except ImportError:  # fallback, more likely to be blocked
    import requests as http
    IMPERSONATE = {}

MAX_PRICE = float(os.environ.get("MAX_PRICE", "750"))
STATE_FILE = Path(__file__).with_name("state.json")
CHECK_EVERY_SECONDS = 4 * 60  # time between checks inside one run

# Only disc versions. Add or remove links here.
PRODUCTS = [
    {"store": "PlayStation Direct (Sony)",
     "name": "PS5 Slim con lettore 1TB (CFI-2100)",
     "url": "https://direct.playstation.com/it-it/buy-consoles/playstation5-console-1-tb"},
    {"store": "PlayStation Direct (Sony)",
     "name": "PS5 Slim con lettore (CFI-2000)",
     "url": "https://direct.playstation.com/it-it/buy-consoles/playstation5-console-model-group-slim"},
    # MediaWorld refuses automated checks (HTTP 403), so it is not checked here.
    # Use MediaWorld's own "avvisami" alert on the product page instead.
    {"store": "Unieuro",
     "name": "Sony PlayStation 5 Slim 1TB (con lettore)",
     "url": "https://www.unieuro.it/online/Console-Playstation-5/Console-PlayStation-5-edizione-gruppo-modello-slim-pidSON1000049741"},
    {"store": "Unieuro",
     "name": "Sony PlayStation 5 1TB con lettore + 2 DualSense (bundle)",
     "url": "https://www.unieuro.it/online/Console-Playstation-5/1000050116-pidSON1000050116"},
]

HEADERS = {
    "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

SOLD_OUT_TEXT = ["scorte attualmente esaurite", "attualmente esaurit", "prodotto esaurito",
                 "temporaneamente non disponibile"]
IN_STOCK_WORDS = ["aggiungi al carrello", "add to cart", "acquista ora", "compra ora"]
# "esaurit" covers esaurito / esaurita / esauriti / esaurite
# (Sony's page says "Scorte attualmente esaurite" when sold out)
OUT_WORDS = ["non disponibile", "esaurit", "out of stock", "currently unavailable",
             "sold out", "torna più tardi", "outofstock"]


# ---------------------------------------------------------------- parsing

def to_price(value):
    """'649,99' / '649.99' / '1.049,99' / 649.99 -> float or None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = re.sub(r"[^\d,\.]", "", str(value))
    if not s:
        return None
    if "," in s and "." in s:          # 1.049,99
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:                      # 649,99
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def iter_jsonld(html):
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>',
                         html, re.S | re.I):
        try:
            data = json.loads(unescape(m.group(1).strip()))
        except (json.JSONDecodeError, ValueError):
            continue
        stack = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                yield item
                for key in ("@graph", "offers", "itemListElement"):
                    if key in item:
                        stack.append(item[key])


def parse_jsonld(html):
    """Return (in_stock, price) from schema.org Offer data, or (None, None)."""
    found = False
    in_stock, price = None, None
    for obj in iter_jsonld(html):
        typ = str(obj.get("@type", ""))
        if "Offer" not in typ:
            continue
        found = True
        avail = str(obj.get("availability", "")).lower()
        p = to_price(obj.get("price") or obj.get("lowPrice"))
        if "instock" in avail or "limitedavailability" in avail or "onlineonly" in avail:
            if price is None or (p is not None and p < price):
                in_stock, price = True, p
        elif in_stock is None:
            in_stock = False
            price = price if price is not None else p
    return (in_stock, price) if found else (None, None)


def parse_unieuro_title(html):
    """Unieuro titles look like: 'Name|SON1000049741|inStock|649.99|1'."""
    m = re.search(r"<title>([^<]*)</title>", html, re.I)
    if not m:
        return None, None
    parts = unescape(m.group(1)).split("|")
    if len(parts) >= 4:
        status = parts[2].strip().lower()
        if status in ("instock", "lowstock", "outofstock"):
            return status != "outofstock", to_price(parts[3])
    return None, None


def parse_fallback(html):
    text = re.sub(r"<[^>]+>", " ", html).lower()
    price = None
    m = re.search(r"(\d{3}[\.,]\d{2})\s*(?:€|&euro;)", html) or \
        re.search(r"€\s*(\d{3}[\.,]\d{2})", html)
    if m:
        price = to_price(m.group(1))
    has_buy = any(w in text for w in IN_STOCK_WORDS)
    has_out = any(w in text for w in OUT_WORDS)
    if has_buy and not has_out:
        return True, price
    if has_out:
        return False, price
    return None, price


def check(product):
    """Return dict with status: 'in_stock' | 'out' | 'unknown' | 'error'."""
    try:
        r = http.get(product["url"], headers=HEADERS, timeout=30, **IMPERSONATE)
    except Exception as e:  # network error, block, timeout
        return {"status": "error", "detail": f"{type(e).__name__}: {e}"[:150]}
    if r.status_code != 200:
        return {"status": "error", "detail": f"HTTP {r.status_code}"}
    html = r.text

    # Visible "sold out" text beats hidden page data (Sony's page data can say
    # InStock while the page itself shows "Scorte attualmente esaurite").
    visible = re.sub(r"<script.*?</script>|<[^>]+>", " ", html, flags=re.S | re.I).lower()
    sold_out_text = any(w in visible for w in SOLD_OUT_TEXT)

    for parser in (parse_unieuro_title, parse_jsonld, parse_fallback):
        in_stock, price = parser(html)
        if in_stock and price is None:
            # "in stock" without a price = page not read reliably -> no alert
            return {"status": "unknown", "detail": f"{parser.__name__}: in stock but no price"}
        if in_stock is not None:
            if in_stock and sold_out_text and parser is not parse_unieuro_title:
                return {"status": "out", "price": price, "via": parser.__name__ + "+sold-out-text"}
            return {"status": "in_stock" if in_stock else "out", "price": price,
                    "via": parser.__name__}
    return {"status": "unknown", "detail": "page structure not recognised"}


# ---------------------------------------------------------------- telegram

def send_telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_ids = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
    if not token or not chat_ids:
        print("!! TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set; message:\n" + text)
        return
    for cid in chat_ids:
        try:
            r = http.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": cid, "text": text, "parse_mode": "HTML",
                                "disable_web_page_preview": False}, timeout=20)
            if r.status_code != 200:
                print(f"!! Telegram error for {cid}: {r.status_code} {r.text[:200]}")
        except Exception as e:
            print(f"!! Telegram send failed for {cid}: {e}")


def fmt_price(p):
    return f"{p:.2f} €".replace(".", ",") if p is not None else "قیمت نامشخص"


# ---------------------------------------------------------------- main

def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def run_once(test_mode=False):
    state = load_state()
    new_state = {}
    report = []

    for prod in PRODUCTS:
        res = check(prod)
        price = res.get("price")
        good = res["status"] == "in_stock" and (price is None or price <= MAX_PRICE)
        print(f"[{prod['store']}] {prod['name']}: {res}")

        was_good = state.get(prod["url"], False)
        # if the site failed this time, keep the previous state (avoids repeat alerts)
        new_state[prod["url"]] = was_good if res["status"] in ("error", "unknown") else good

        if good and not was_good:
            send_telegram(
                "🎮 <b>PS5 دیسک‌دار موجود شد!</b>\n\n"
                f"🏪 {prod['store']}\n"
                f"📦 {prod['name']}\n"
                f"💶 {fmt_price(price)}\n\n"
                f"👉 <a href=\"{prod['url']}\">همین الان بخر</a>\n{prod['url']}"
            )

        icon = {"in_stock": "✅", "out": "❌", "unknown": "❔", "error": "⚠️"}[res["status"]]
        extra = fmt_price(price) if res["status"] in ("in_stock", "out") else res.get("detail", "")
        report.append(f"{icon} {prod['store']} – {prod['name']}: {extra}")
        time.sleep(2)

    STATE_FILE.write_text(json.dumps(new_state, indent=2))

    if test_mode:
        send_telegram("🧪 <b>تست ربات PS5</b> (سقف قیمت: "
                      f"{MAX_PRICE:.0f} €)\n\n" + "\n".join(report))


def main():
    """--test: one check + report.  --loop N: keep checking for N minutes."""
    if "--test" in sys.argv:
        run_once(test_mode=True)
        return
    minutes = 0
    if "--loop" in sys.argv:
        minutes = float(sys.argv[sys.argv.index("--loop") + 1])
    end = time.time() + minutes * 60
    while True:
        print(time.strftime("--- check %H:%M:%S UTC", time.gmtime()))
        run_once()
        if time.time() + CHECK_EVERY_SECONDS > end:
            break
        time.sleep(CHECK_EVERY_SECONDS)


if __name__ == "__main__":
    main()
