import json
import os
import random
import re
import statistics
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from curl_cffi import requests as curl_requests

WATCHLIST_FILE = "watchlist.json"
STATE_FILE = "state.json"

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
TEST_MODE = os.environ.get("TEST_MODE", "false").lower() == "true"

ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")

BLOCK_SIGNATURES = [
    "enter the characters you see below",
    "sorry, we just need to make sure you're not a robot",
    "automated access to amazon data",
    "access denied",
    "akamai",
    "just a moment...",
    "attention required! | cloudflare",
    "verify you are human",
    "captcha",
]

OUT_OF_STOCK_PHRASES = [
    "currently unavailable",
    "out of stock",
    "temporarily out of stock",
    "sold out",
    "غير متوفر",
    "نفذت الكمية",
    "نفدت الكمية",
    "unavailable",
]


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def send_telegram(text):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("[WARN] Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID.")
        print(text)
        return False
    api_url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "disable_web_page_preview": False,
    }
    try:
        r = curl_requests.post(api_url, json=payload, timeout=20)
        return r.status_code == 200
    except Exception as e:
        print(f"[ERROR] Telegram send failed: {e}")
        return False


def parse_price(raw_text):
    if raw_text is None:
        return None
    if isinstance(raw_text, (int, float)):
        return float(raw_text) if raw_text > 0 else None
    text = str(raw_text).translate(ARABIC_DIGITS)
    text = text.replace("\xa0", " ").replace("٬", ",").replace("٫", ".")
    matches = re.findall(r"\d[\d,]*(?:\.\d{1,2})?", text)
    if not matches:
        return None
    for m in matches:
        try:
            val = float(m.replace(",", ""))
            if val > 1:
                return val
        except ValueError:
            continue
    return None


def fetch_html(url):
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-EG,en;q=0.9,ar-EG;q=0.8",
        "Cache-Control": "no-cache",
        "Upgrade-Insecure-Requests": "1",
    }
    time.sleep(random.uniform(1.2, 3.0))
    try:
        resp = curl_requests.get(
            url,
            headers=headers,
            impersonate="chrome",
            timeout=25,
            allow_redirects=True,
        )
    except Exception as e:
        return None, f"Network/Timeout error: {e}"

    if resp.status_code in (403, 429, 503):
        return None, f"HTTP {resp.status_code} (Blocked by store anti-bot)"
    if resp.status_code != 200:
        return None, f"HTTP {resp.status_code}"

    html = resp.text or ""
    low = html.lower()
    if len(html) < 1500:
        return None, "Empty/truncated page returned (possible anti-bot wall)"
    for sig in BLOCK_SIGNATURES:
        if sig in low and "add to cart" not in low and "add-to-cart" not in low:
            return None, f"Anti-Bot / CAPTCHA triggered ({sig})"
    return html, None


def extract_json_ld_product(soup):
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except Exception:
            continue
        items = data if isinstance(data, list) else [data]
        expanded = []
        for it in items:
            if isinstance(it, dict) and "@graph" in it and isinstance(it["@graph"], list):
                expanded.extend(it["@graph"])
            else:
                expanded.append(it)
        for obj in expanded:
            if not isinstance(obj, dict):
                continue
            otype = obj.get("@type", "")
            if isinstance(otype, list):
                is_prod = "Product" in otype
            else:
                is_prod = otype == "Product"
            if not is_prod:
                continue
            offers = obj.get("offers")
            if isinstance(offers, list) and offers:
                offers = offers[0]
            if not isinstance(offers, dict):
                continue
            price = parse_price(offers.get("price") or offers.get("lowPrice"))
            avail = str(offers.get("availability", "")).lower()
            in_stock = True
            if "outofstock" in avail or "soldout" in avail or "discontinued" in avail:
                in_stock = False
            seller_obj = offers.get("seller")
            seller_name = ""
            if isinstance(seller_obj, dict):
                seller_name = str(seller_obj.get("name", "")).strip()
            elif isinstance(seller_obj, str):
                seller_name = seller_obj.strip()
            return {
                "title": str(obj.get("name", "")).strip(),
                "price": price,
                "in_stock": in_stock,
                "seller": seller_name,
                "fulfilled_by": "",
            }
    return None


def classify_seller(store, seller, fulfilled_by):
    s = (seller or "").strip()
    f = (fulfilled_by or "").strip()
    combined = f"{s} {f}".lower()

    if store == "amazon_eg":
        if "amazon" in combined:
            label = f"Official / Fulfilled by Amazon.eg ({s or 'Amazon.eg'})"
            return f"✅ {label}"
        if s:
            return f"⚠️ 3rd-Party ({s}) — Verify seller rating before buying"
        return "❓ Seller unclear — Check seller box before buying"

    if store == "noon_eg":
        if "noon" in combined or "express" in combined:
            return "✅ Official / Noon Express"
        if s:
            return f"⚠️ 3rd-Party ({s}) — Verify seller rating before buying"
        return "❓ Seller unclear — Check seller box before buying"

    if store == "jumia_eg":
        if "official" in combined or "jumia" in combined:
            return f"✅ Official / Jumia Express ({s or 'Jumia'})"
        if s:
            return f"⚠️ 3rd-Party ({s}) — Verify seller rating before buying"
        return "❓ Seller unclear — Check seller box before buying"

    direct_stores = {
        "2b": "2B Egypt",
        "btech": "B.TECH",
        "raya": "Raya Shop",
    }
    if store in direct_stores:
        if s and direct_stores[store].lower().split()[0] not in s.lower():
            return f"⚠️ Marketplace Seller ({s}) — Check store rating"
        return f"✅ Direct Retailer ({direct_stores[store]})"

    if s:
        return f"ℹ️ Seller: {s}"
    return "❓ Seller unclear — Check listing before buying"


def parse_amazon_product(soup):
    title_el = soup.select_one("#productTitle")
    title = title_el.get_text(strip=True) if title_el else ""

    price = None
    price_selectors = [
        "#corePriceDisplay_desktop_feature_div .a-price .a-offscreen",
        "#corePrice_feature_div .a-price .a-offscreen",
        "#priceblock_ourprice",
        "#priceblock_dealprice",
        ".apexPriceToPay .a-offscreen",
        ".a-price .a-offscreen",
    ]
    for sel in price_selectors:
        el = soup.select_one(sel)
        if el:
            p = parse_price(el.get_text(" ", strip=True))
            if p:
                price = p
                break

    avail_el = soup.select_one("#availability")
    avail_text = avail_el.get_text(" ", strip=True).lower() if avail_el else ""
    add_btn = soup.select_one("#add-to-cart-button, #buy-now-button")

    in_stock = True
    if any(ph in avail_text for ph in OUT_OF_STOCK_PHRASES):
        in_stock = False
    elif not add_btn and not price:
        in_stock = False

    seller = ""
    fulfilled = ""
    seller_el = soup.select_one("#sellerProfileTriggerId")
    if seller_el:
        seller = seller_el.get_text(strip=True)
    merchant_el = soup.select_one("#merchant-info, #merchantInfoFeature_feature_div, #tabular-buybox")
    if merchant_el:
        mtext = merchant_el.get_text(" ", strip=True)
        if not seller:
            m_sold = re.search(r"Sold by\s+([^.\n]+)", mtext, re.IGNORECASE)
            if m_sold:
                seller = m_sold.group(1).strip()[:50]
        if "amazon.eg" in mtext.lower() or "fulfilled by amazon" in mtext.lower() or "ships from amazon" in mtext.lower():
            fulfilled = "Amazon.eg"

    return {
        "title": title,
        "price": price,
        "in_stock": in_stock,
        "seller": seller,
        "fulfilled_by": fulfilled,
    }


def parse_jumia_product(soup):
    jld = extract_json_ld_product(soup) or {}
    title = jld.get("title") or (soup.select_one("h1").get_text(strip=True) if soup.select_one("h1") else "")
    price = jld.get("price")
    if not price:
        p_el = soup.select_one(".-b.-ubpt.-tal.-fs24, span.-b.-ltr.-tal.-fs24")
        if p_el:
            price = parse_price(p_el.get_text(" ", strip=True))

    page_text = soup.get_text(" ", strip=True).lower()
    in_stock = jld.get("in_stock", True)
    if "out of stock" in page_text[:4000] or "غير متوفر" in page_text[:4000]:
        if not soup.select_one("button.add, form#add-to-cart"):
            in_stock = False

    seller = jld.get("seller", "")
    fulfilled = ""
    if "official store" in page_text[:5000] or "متجر رسمي" in page_text[:5000]:
        fulfilled = "Official Store"
    if not seller:
        s_el = soup.select_one(".-hr.-pas p.-m.-pbs, section.-pts.-pbm p")
        if s_el:
            seller = s_el.get_text(strip=True)[:50]

    return {
        "title": title,
        "price": price,
        "in_stock": in_stock,
        "seller": seller,
        "fulfilled_by": fulfilled,
    }


def parse_generic_product(soup):
    jld = extract_json_ld_product(soup)
    if jld and jld.get("price"):
        return jld

    title = ""
    if soup.select_one("h1"):
        title = soup.select_one("h1").get_text(strip=True)
    elif soup.title:
        title = soup.title.get_text(strip=True)

    price = None
    meta_price = soup.select_one(
        'meta[property="product:price:amount"], meta[itemprop="price"], meta[name="twitter:data1"]'
    )
    if meta_price and meta_price.get("content"):
        price = parse_price(meta_price["content"])

    if not price:
        for sel in [
            ".price-wrapper .price",
            ".special-price .price",
            ".product-info-price .price",
            "[data-price-amount]",
            ".price",
        ]:
            el = soup.select_one(sel)
            if el:
                raw = el.get("data-price-amount") or el.get_text(" ", strip=True)
                p = parse_price(raw)
                if p:
                    price = p
                    break

    text_head = soup.get_text(" ", strip=True).lower()[:5000]
    in_stock = True
    if any(ph in text_head for ph in OUT_OF_STOCK_PHRASES):
        if "add to cart" not in text_head and "أضف إلى العربة" not in text_head and "أضف للسلة" not in text_head:
            in_stock = False

    return {
        "title": title,
        "price": price,
        "in_stock": in_stock,
        "seller": "",
        "fulfilled_by": "",
    }


def parse_product_page(store, html):
    soup = BeautifulSoup(html, "lxml")
    if store == "amazon_eg" or "amazon." in store:
        data = parse_amazon_product(soup)
    elif store == "jumia_eg":
        data = parse_jumia_product(soup)
    else:
        data = parse_generic_product(soup)

    if not data.get("price"):
        fallback = extract_json_ld_product(soup)
        if fallback and fallback.get("price"):
            data["price"] = fallback["price"]
            data["title"] = data.get("title") or fallback.get("title", "")
            data["in_stock"] = fallback.get("in_stock", data.get("in_stock", True))
    return data


def parse_category_cards(store, base_url, html):
    soup = BeautifulSoup(html, "lxml")
    cards = []

    if store == "amazon_eg" or "amazon." in store:
        for div in soup.select('div[data-component-type="s-search-result"]'):
            title_el = div.select_one("h2 span")
            link_el = div.select_one("h2 a, a.a-link-normal.s-no-outline")
            price_el = div.select_one(".a-price .a-offscreen")
            if not (title_el and link_el and price_el):
                continue
            price = parse_price(price_el.get_text(" ", strip=True))
            if not price:
                continue
            href = urljoin(base_url, link_el.get("href", "")).split("?")[0]
            cards.append({
                "title": title_el.get_text(" ", strip=True),
                "price": price,
                "url": href,
            })
        return cards

    if store == "jumia_eg":
        for art in soup.select("article.prd"):
            title_el = art.select_one("h3.name")
            price_el = art.select_one("div.prc")
            link_el = art.select_one("a.core")
            if not (title_el and price_el and link_el):
                continue
            price = parse_price(price_el.get_text(" ", strip=True))
            if not price:
                continue
            cards.append({
                "title": title_el.get_text(" ", strip=True),
                "price": price,
                "url": urljoin(base_url, link_el.get("href", "")),
            })
        return cards

    # Generic fallback for 2B, B.TECH, Raya, international category pages
    for item in soup.select("li.product-item, div.product-item, div.product-card, article.product"):
        link_el = item.select_one("a[href]")
        title_el = item.select_one("a.product-item-link, h2, h3, .product-title")
        price_el = item.select_one(".special-price .price, .price")
        if not (link_el and title_el and price_el):
            continue
        price = parse_price(price_el.get_text(" ", strip=True))
        if not price:
            continue
        cards.append({
            "title": title_el.get_text(" ", strip=True),
            "price": price,
            "url": urljoin(base_url, link_el.get("href", "")),
        })
    return cards


def is_quiet_hour(settings):
    if not settings.get("quiet_hours_enabled", True):
        return False
    offset = int(settings.get("cairo_utc_offset", 2))
    now_local = datetime.now(timezone.utc) + timedelta(hours=offset)
    h = now_local.hour
    start = int(settings.get("quiet_start_hour", 1))
    end = int(settings.get("quiet_end_hour", 7))
    if start < end:
        return start <= h < end
    return h >= start or h < end


def record_health_failure(state, watch, error_msg, settings):
    now_ts = int(time.time())
    key = watch["id"]
    rec = state["failures"].get(key, {"count": 0, "last_alert_ts": 0, "alerted": False})
    rec["count"] += 1
    rec["last_error"] = error_msg
    threshold = int(settings.get("health_fail_threshold", 3))

    should_alert = (
        rec["count"] == threshold
        or (rec["count"] > threshold and (now_ts - rec["last_alert_ts"]) >= 12 * 3600)
    )
    if should_alert:
        msg = (
            f"🚨 BOT HEALTH ALERT | {watch['store'].upper()}\n"
            f"Item: {watch['name']}\n"
            f"Consecutive Failures: {rec['count']}\n"
            f"Reason: {error_msg}\n"
            f"Action: Check link or switch this store to Android fallback if blocked.\n"
            f"🔗 {watch['url']}"
        )
        send_telegram(msg)
        rec["last_alert_ts"] = now_ts
        rec["alerted"] = True

    state["failures"][key] = rec
    return True


def record_health_success(state, watch):
    key = watch["id"]
    rec = state["failures"].get(key)
    if rec and rec.get("count", 0) > 0:
        if rec.get("alerted"):
            send_telegram(
                f"✅ BOT RECOVERED | {watch['store'].upper()}\n"
                f"Item: {watch['name']} is loading normally again."
            )
        state["failures"][key] = {"count": 0, "last_alert_ts": 0, "alerted": False}
        return True
    return False


def update_baseline_history(state, key, price):
    now_ts = int(time.time())
    hist = state["history"].get(key, [])
    # Record a baseline snapshot at most once every 4 hours to keep git commits tiny
    if not hist or (now_ts - hist[-1]["ts"]) >= 4 * 3600:
        hist.append({"ts": now_ts, "price": price})
        state["history"][key] = hist[-60:]
        return True
    return False


def get_true_baseline(state, key, manual_baseline=None):
    hist = state["history"].get(key, [])
    if len(hist) >= 3:
        return round(statistics.median([h["price"] for h in hist]), 2), f"{len(hist)}-sample median"
    if manual_baseline:
        return float(manual_baseline), "manual baseline"
    return None, None


def should_send_deal_alert(state, alert_key, price, in_stock, cooldown_hours):
    now_ts = int(time.time())
    prev = state["alerts"].get(alert_key)
    if not prev:
        return True
    if prev.get("was_out_of_stock") and in_stock:
        return True
    elapsed_hours = (now_ts - prev.get("ts", 0)) / 3600.0
    if elapsed_hours >= cooldown_hours:
        return True
    # Break cooldown immediately if price drops another 3%+
    if price <= prev.get("price", price) * 0.97:
        return True
    return False


def format_store_name(store):
    names = {
        "amazon_eg": "Amazon.eg",
        "noon_eg": "Noon Egypt",
        "jumia_eg": "Jumia Egypt",
        "2b": "2B Egypt",
        "btech": "B.TECH",
        "raya": "Raya Shop",
    }
    return names.get(store, store.upper())


def process_product_watch(watch, state, settings):
    changed = False
    html, err = fetch_html(watch["url"])
    if err:
        return record_health_failure(state, watch, err, settings)

    data = parse_product_page(watch["store"], html)
    if not data.get("price") and data.get("in_stock"):
        return record_health_failure(
            state, watch, "Layout changed or price not found on page", settings
        )

    if record_health_success(state, watch):
        changed = True

    alert_key = watch["url"]
    if not data.get("in_stock"):
        prev = state["alerts"].get(alert_key, {})
        if not prev.get("was_out_of_stock"):
            prev["was_out_of_stock"] = True
            state["alerts"][alert_key] = prev
            changed = True
        print(f"[INFO] Out of stock: {watch['name']}")
        return changed

    price = data["price"]
    if update_baseline_history(state, watch["id"], price):
        changed = True

    baseline, baseline_label = get_true_baseline(
        state, watch["id"], watch.get("manual_baseline_price")
    )
    drop_pct = 0.0
    if baseline and baseline > 0:
        drop_pct = round(((baseline - price) / baseline) * 100.0, 1)

    target = watch.get("target_price")
    req_drop = watch.get("drop_percent")
    reasons = []
    if target and price <= float(target):
        reasons.append(f"Fixed Target (<= {int(target):,} EGP)")
    if req_drop and baseline and drop_pct >= float(req_drop):
        reasons.append(f"Real Drop (-{drop_pct}% vs {baseline_label})")

    if not reasons:
        print(f"[INFO] {watch['name']}: {price:,.0f} EGP (no trigger)")
        return changed

    mega_override = (
        drop_pct >= float(settings.get("mega_deal_drop_percent", 25))
        or (target and price <= float(target) * 0.85)
    )
    if is_quiet_hour(settings) and not mega_override:
        print(f"[INFO] Suppressed during quiet hours: {watch['name']} @ {price:,.0f} EGP")
        return changed

    cooldown_h = float(settings.get("cooldown_hours", 6))
    if not should_send_deal_alert(state, alert_key, price, True, cooldown_h):
        print(f"[INFO] Cooldown active for {watch['name']} @ {price:,.0f} EGP")
        return changed

    header_tag = "🚨 FLASH OVERRIDE | " if (is_quiet_hour(settings) and mega_override) else "🔥 DEAL ALERT | "
    seller_flag = classify_seller(watch["store"], data.get("seller"), data.get("fulfilled_by"))
    drop_line = (
        f"📉 Real Drop: -{drop_pct}% vs {baseline_label} ({baseline:,.0f} EGP)\n"
        if baseline and drop_pct > 0
        else ""
    )
    target_txt = f"  (Target: <= {float(target):,.0f} EGP)" if target else ""
    msg = (
        f"{header_tag}{format_store_name(watch['store'])}\n"
        f"{data.get('title') or watch['name']}\n\n"
        f"💰 Price: {price:,.0f} EGP{target_txt}\n"
        f"{drop_line}"
        f"📦 Stock: ✅ IN STOCK\n"
        f"🛡️ Seller: {seller_flag}\n"
        f"🎯 Trigger: {' + '.join(reasons)}\n\n"
        f"👉 BUY NOW: {watch['url']}"
    )
    if send_telegram(msg):
        state["alerts"][alert_key] = {
            "price": price,
            "ts": int(time.time()),
            "was_out_of_stock": False,
        }
        changed = True
    return changed


def matches_category_rules(title, watch):
    t = title.lower()
    for word in watch.get("must_include_all", []):
        if word.lower() not in t:
            return False
    any_group = watch.get("must_include_any", [])
    if any_group and not any(w.lower() in t for w in any_group):
        return False
    bundle_group = watch.get("must_include_bundle_words", [])
    if bundle_group and not any(w.lower() in t for w in bundle_group):
        return False
    for bad in watch.get("must_exclude", []):
        if bad.lower() in t:
            return False
    return True


def process_category_watch(watch, state, settings):
    changed = False
    html, err = fetch_html(watch["url"])
    if err:
        return record_health_failure(state, watch, err, settings)

    cards = parse_category_cards(watch["store"], watch["url"], html)
    if not cards:
        return record_health_failure(
            state, watch, "No product cards parsed on search page (layout/block)", settings
        )

    if record_health_success(state, watch):
        changed = True

    max_price = float(watch["max_price"])
    cooldown_h = float(settings.get("cooldown_hours", 6))
    matches = [
        c for c in cards
        if c["price"] <= max_price and matches_category_rules(c["title"], watch)
    ]

    # Verify top 3 matching candidates directly on their product pages for stock & seller
    verified_count = 0
    for card in sorted(matches, key=lambda x: x["price"])[:3]:
        if not should_send_deal_alert(state, card["url"], card["price"], True, cooldown_h):
            continue

        mega_override = card["price"] <= max_price * 0.85
        if is_quiet_hour(settings) and not mega_override:
            continue

        p_html, p_err = fetch_html(card["url"])
        if p_err:
            continue
        p_data = parse_product_page(watch["store"], p_html)
        if not p_data.get("in_stock"):
            continue
        final_price = p_data.get("price") or card["price"]
        if final_price > max_price:
            continue

        seller_flag = classify_seller(watch["store"], p_data.get("seller"), p_data.get("fulfilled_by"))
        header_tag = "🚨 FLASH OVERRIDE | " if (is_quiet_hour(settings) and mega_override) else "🔎 CATEGORY DEAL | "
        msg = (
            f"{header_tag}{format_store_name(watch['store'])}\n"
            f"{p_data.get('title') or card['title']}\n\n"
            f"💰 Price: {final_price:,.0f} EGP  (Budget: <= {max_price:,.0f} EGP)\n"
            f"📦 Stock: ✅ VERIFIED IN STOCK\n"
            f"🛡️ Seller: {seller_flag}\n"
            f"🎯 Category Watch: {watch['name']}\n\n"
            f"👉 BUY NOW: {card['url']}"
        )
        if send_telegram(msg):
            state"alerts" = {.
                "price": final_price,
                "ts": int(time.time()),
                "was_out_of_stock": False,
            }
            changed = True
            verified_count += 1

    print(f"[INFO] Category '{watch['name']}': scanned {len(cards)} items, alerted {verified_count}")
    return changed


def main():
    if TEST_MODE:
        ok = send_telegram(
            "🔥 TEST ALERT | Amazon.eg\n"
            "Your 24/7 Egypt Price Tracker is LIVE!\n\n"
            "💰 Price: 1,499 EGP  (Target: <= 1,600 EGP)\n"
            "📉 Real Drop: -21% vs 14-day baseline (1,899 EGP)\n"
            "📦 Stock: ✅ IN STOCK\n"
            "🛡️ Seller: ✅ Official / Fulfilled by Amazon.eg\n"
            "🎯 Health Monitor & Quiet Hours: ACTIVE"
        )
        print("Test alert sent:", ok)
        return

    config = load_json(WATCHLIST_FILE, {})
    settings = config.get("settings", {})
    watches = config.get("watches", [])
    state = load_json(STATE_FILE, {"alerts": {}, "history": {}, "failures": {}})

    state_changed = False
    for watch in watches:
        if not watch.get("enabled", True):
            continue
        try:
            if watch.get("mode") == "category":
                if process_category_watch(watch, state, settings):
                    state_changed = True
            else:
                if process_product_watch(watch, state, settings):
                    state_changed = True
        except Exception as e:
            if record_health_failure(state, watch, f"Unexpected error: {e}", settings):
                state_changed = True

    if state_changed or not os.path.exists(STATE_FILE):
        save_json(STATE_FILE, state)
        print("[INFO] state.json updated.")
    else:
        print("[INFO] No state changes this run.")


if __name__ == "__main__":
    main()
