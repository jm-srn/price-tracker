"""
iPhone 13 Price History Tracker Backend (v2.1 — All Prices in Philippine Pesos ₱)
---------------------------------------------------------------------------------
A self-contained FastAPI backend designed for Apple Shortcuts on iPhone 13.
Supports share links from Shopee, Lazada, Taobao, and Pinduoduo.

Features:
- Unshortens mobile app links and parses Taobao Taokouling codes.
- Extracts real live product titles and prices (no fake demo data).
- Automatically converts foreign currencies (CNY, USD, SGD, MYR) into Philippine Pesos (₱)
  using live exchange rates so all charts and history are in PHP.
- Logs genuine price history in SQLite and renders a dark-mode PNG chart for iOS Quick Look.
- Optional ScraperAPI support (to bypass anti-bot blocks) and ntfy.sh huge discount alerts.
"""

import hashlib
import html
import json
import os
import re
import sqlite3
import time
import urllib.parse
from contextlib import contextmanager
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel

# =============================================================================
# 1. APP CONFIGURATION & SETTINGS
# =============================================================================

app = FastAPI(
    title="iPhone Price History Tracker API",
    description="Tracks real live prices from Shopee, Lazada, Taobao, and Pinduoduo in Philippine Pesos (PHP).",
    version="2.2.0",
)

DB_PATH = "price_tracker.db"

# Optional environment variables you can add in Render later:
# - SCRAPER_API_KEY: Free key from scraperapi.com to bypass Shopee/Lazada anti-bot blocks
# - NTFY_TOPIC: A secret channel name on ntfy.sh to send huge discount alerts to you & your wife
# - DISCOUNT_ALERT_PERCENT: Minimum % price drop to trigger an alert (default: 15%)
SCRAPER_API_KEY = os.getenv("SCRAPER_API_KEY", "").strip()
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "").strip()
DISCOUNT_ALERT_PERCENT = float(os.getenv("DISCOUNT_ALERT_PERCENT", "15"))

# Realistic mobile browser headers to help follow mobile app share redirects
MOBILE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
    ),
    "Accept-Language": "en-PH,en-US;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# Desktop & social-preview headers to prevent Shopee from bouncing to its mobile app/login wall
DESKTOP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-PH,en-US;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

SOCIAL_PREVIEW_HEADERS = {
    "User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
    "Accept-Language": "en-PH,en;q=0.9",
}

# In-memory cache for live exchange rates (value = how many PHP per 1 unit of foreign currency)
FALLBACK_RATES_TO_PHP: Dict[str, float] = {
    "PHP": 1.0,
    "CNY": 8.10,   # Chinese Yuan (Taobao / Pinduoduo)
    "USD": 58.00,
    "SGD": 43.00,
    "MYR": 13.00,
    "THB": 1.65,
    "VND": 0.0023,
    "IDR": 0.0036,
}

_rates_cache: Dict[str, float] = dict(FALLBACK_RATES_TO_PHP)
_rates_last_updated: float = 0.0
RATES_CACHE_TTL_SECONDS = 6 * 3600  # Refresh live exchange rates every 6 hours


# =============================================================================
# 2. DATABASE SETUP (SQLite)
# =============================================================================

@contextmanager
def get_db():
    """Context manager for safe SQLite database connections."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    """Creates the products and price_history tables if they do not exist."""
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                product_id TEXT NOT NULL,
                title TEXT NOT NULL,
                resolved_url TEXT NOT NULL,
                currency TEXT NOT NULL DEFAULT 'PHP',
                created_at TEXT NOT NULL,
                UNIQUE(platform, product_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS price_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_db_id INTEGER NOT NULL,
                price REAL NOT NULL,
                recorded_at TEXT NOT NULL,
                FOREIGN KEY (product_db_id) REFERENCES products(id)
            )
            """
        )


init_db()


# =============================================================================
# 3. REQUEST & RESPONSE MODELS
# =============================================================================

class ShareRequest(BaseModel):
    """Payload sent by the iPhone 13 Apple Shortcut."""
    raw_text: str
    manual_price: Optional[float] = None


class PriceCheckResponse(BaseModel):
    """Structured response returned to the iPhone Shortcut (always in PHP)."""
    platform: str
    product_id: str
    title: str
    resolved_url: str
    currency: str
    current_price: Optional[float]
    lowest_price: Optional[float]
    highest_price: Optional[float]
    status_badge: str
    summary_text: str
    chart_url: str
    history_points: int
    price_source: str
    original_price_note: Optional[str] = None


# =============================================================================
# 4. LIVE CURRENCY CONVERSION TO PHILIPPINE PESOS (PHP)
# =============================================================================

async def get_php_exchange_rates() -> Dict[str, float]:
    """
    Fetches live exchange rates into Philippine Pesos (PHP) from open.er-api.com
    and caches them for 6 hours. Falls back safely to default rates if offline.
    """
    global _rates_cache, _rates_last_updated

    now = time.time()
    if _rates_last_updated > 0 and (now - _rates_last_updated) < RATES_CACHE_TTL_SECONDS:
        return _rates_cache

    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            resp = await client.get("https://open.er-api.com/v6/latest/PHP")
            if resp.status_code == 200:
                data = resp.json()
                php_based_rates = data.get("rates", {})
                updated = dict(FALLBACK_RATES_TO_PHP)
                for code in ("CNY", "USD", "SGD", "MYR", "THB", "VND", "IDR"):
                    rate_from_php = php_based_rates.get(code)
                    if rate_from_php and rate_from_php > 0:
                        # Invert rate: 1 unit of foreign currency in PHP
                        updated[code] = round(1.0 / float(rate_from_php), 6)
                updated["PHP"] = 1.0
                _rates_cache = updated
                _rates_last_updated = now
    except Exception:
        # Keep fallback or previously cached rates if the rate API is unreachable
        pass

    return _rates_cache


async def convert_to_php(amount: float, source_currency: str) -> Tuple[float, Optional[str]]:
    """
    Converts any detected price into Philippine Pesos (PHP).

    Returns:
        (php_amount, original_price_note)
    """
    code = (source_currency or "PHP").upper().strip()
    if code in ("PHP", "₱", "PESO"):
        return round(amount, 2), None

    rates = await get_php_exchange_rates()
    rate = rates.get(code, 1.0)
    php_amount = round(amount * rate, 2)

    symbol_map = {"CNY": "¥", "USD": "$", "SGD": "S$", "MYR": "RM", "THB": "฿"}
    sym = symbol_map.get(code, f"{code} ")
    note = f"from {sym}{amount:,.2f} @ ₱{rate:.2f}/{code}"
    return php_amount, note


# =============================================================================
# 5. LINK EXTRACTION, LIVE FETCHING & PLATFORM PARSING
# =============================================================================

def extract_url(raw_text: str) -> Optional[str]:
    """Finds the first HTTP/HTTPS URL inside messy mobile share text."""
    match = re.search(r"https?://[^\s<>\"'\]\)]+", raw_text)
    if match:
        return match.group(0).rstrip(".,!?;:")
    return None


def extract_taokouling(raw_text: str) -> Optional[str]:
    """Detects Taobao/Tmall Taokouling codes such as '￥AbCdEf12345￥'."""
    patterns = [
        r"[￥¥$€₴¢£]([A-Za-z0-9]{8,15})[￥¥$€₴¢£]",
        r"([0-9]{1,2}\s*[￥¥][A-Za-z0-9]{8,15}[￥¥])",
    ]
    for pat in patterns:
        match = re.search(pat, raw_text)
        if match:
            return match.group(1).strip()
    return None


async def fetch_page_and_resolve(short_url: str) -> Tuple[str, str]:
    """
    Follows HTTP redirects to convert short mobile links into full product URLs
    and returns both the resolved URL and the initial HTML content.
    Unwraps Shopee login-wall redirects (?next=...) to recover the real product URL.
    """
    resolved_url = short_url
    html_text = ""

    # Use desktop headers for Shopee short links to avoid iOS app-download/homepage bounces
    is_shopee_link = any(k in short_url.lower() for k in ("shopee.", "shp.ee"))
    headers = DESKTOP_HEADERS if is_shopee_link else MOBILE_HEADERS

    try:
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=12.0,
            headers=headers,
        ) as client:
            response = await client.get(short_url)
            resolved_url = str(response.url)

            # Unwrap Shopee's /buyer/login?next=... redirect to recover the real product URL
            if "shopee." in resolved_url.lower() and "/buyer/login" in resolved_url.lower():
                parsed = urllib.parse.urlparse(resolved_url)
                next_urls = urllib.parse.parse_qs(parsed.query).get("next")
                if next_urls:
                    resolved_url = urllib.parse.unquote(next_urls[0])
            elif response.status_code == 200:
                html_text = response.text
    except httpx.HTTPError:
        pass

    return resolved_url, html_text


async def fetch_shopee_preview(canonical_url: str) -> str:
    """
    Attempts to fetch Shopee's link-preview OpenGraph HTML (used by Messenger/WhatsApp)
    which often exposes the real product title and price without triggering a login wall.
    """
    try:
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=10.0,
            headers=SOCIAL_PREVIEW_HEADERS,
        ) as client:
            resp = await client.get(canonical_url)
            if resp.status_code == 200 and "Shop Online with Promos" not in resp.text:
                return resp.text
    except httpx.HTTPError:
        pass
    return ""


async def fetch_via_scraperapi(target_url: str, platform: str) -> str:
    """
    Fetches a JavaScript-rendered product page through ScraperAPI (render=true)
    so dynamic prices on Shopee, Lazada, Taobao, and Pinduoduo become visible.
    """
    if not SCRAPER_API_KEY:
        return ""

    params = {
        "api_key": SCRAPER_API_KEY,
        "url": target_url,
        "render": "true",
    }
    # Use a Philippine desktop session for Shopee/Lazada so prices load in PHP
    if platform in ("Shopee", "Lazada"):
        params["country_code"] = "ph"
        params["device_type"] = "desktop"

    proxy_url = f"https://api.scraperapi.com/?{urllib.parse.urlencode(params)}"
    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            resp = await client.get(proxy_url)
            if resp.status_code == 200 and len(resp.text) > 1000:
                return resp.text
    except httpx.HTTPError:
        pass

    return ""


def identify_platform_and_id(resolved_url: str, raw_text: str) -> Tuple[str, str, str]:
    """
    Identifies the shopping app, extracts a stable product ID,
    and determines the platform's default native currency before PHP conversion.
    """
    url_lower = resolved_url.lower()
    raw_lower = raw_text.lower()

    # --- SHOPEE ---
    if any(k in url_lower for k in ("shopee.", "shp.ee")) or "shopee" in raw_lower:
        default_curr = "PHP"
        if "shopee.sg" in url_lower:
            default_curr = "SGD"
        elif "shopee.com.my" in url_lower:
            default_curr = "MYR"

        # Pattern 1: /product/shop_id/item_id or -i.shop_id.item_id
        m = re.search(r"(?:i\.|product/)(\d+)[./](\d+)", resolved_url)
        if m:
            return "Shopee", f"{m.group(1)}_{m.group(2)}", default_curr
        # Fallback: stable hash of URL path
        clean_path = urllib.parse.urlparse(resolved_url).path or resolved_url
        pid = hashlib.md5(clean_path.encode()).hexdigest()[:10]
        return "Shopee", pid, default_curr

    # --- LAZADA ---
    if any(k in url_lower for k in ("lazada.", "lzd.co")) or "lazada" in raw_lower:
        default_curr = "PHP"
        if "lazada.sg" in url_lower:
            default_curr = "SGD"
        elif "lazada.com.my" in url_lower:
            default_curr = "MYR"

        m = re.search(r"-i(\d+)(?:-s\d+)?\.html", resolved_url)
        if m:
            return "Lazada", m.group(1), default_curr
        pid = hashlib.md5(resolved_url.encode()).hexdigest()[:10]
        return "Lazada", pid, default_curr

    # --- TAOBAO / TMALL ---
    if (
        any(k in url_lower for k in ("taobao.com", "tmall.com", "tb.cn", "taokouling://"))
        or "淘宝" in raw_text
        or "天猫" in raw_text
    ):
        m = re.search(r"[?&]id=(\d+)", resolved_url)
        if m:
            return "Taobao", m.group(1), "CNY"
        tkl = extract_taokouling(raw_text)
        pid = tkl if tkl else hashlib.md5(resolved_url.encode()).hexdigest()[:10]
        return "Taobao", pid, "CNY"

    # --- PINDUODUO ---
    if any(k in url_lower for k in ("pinduoduo.com", "yangkeduo.com")) or "拼多多" in raw_text:
        m = re.search(r"goods_id=(\d+)", resolved_url)
        if m:
            return "Pinduoduo", m.group(1), "CNY"
        pid = hashlib.md5(resolved_url.encode()).hexdigest()[:10]
        return "Pinduoduo", pid, "CNY"

    # --- UNKNOWN PLATFORM ---
    fallback_id = hashlib.md5((resolved_url or raw_text).encode()).hexdigest()[:10]
    return "Unknown", fallback_id, "PHP"


def extract_price_from_text(raw_text: str, default_currency: str) -> Tuple[Optional[float], str]:
    """
    Extracts a real price AND its currency directly from the app's shared text
    (e.g., '₱1,299.00', 'PHP 499', '¥89.50').
    """
    currency_patterns = [
        ("PHP", r"(?:₱|PHP|Php)\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?|[0-9]+(?:\.[0-9]{1,2})?)"),
        ("CNY", r"(?:¥|￥|RMB|CNY)\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?|[0-9]+(?:\.[0-9]{1,2})?)"),
        ("MYR", r"(?:RM|MYR)\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?|[0-9]+(?:\.[0-9]{1,2})?)"),
        ("SGD", r"(?:S\$|SGD)\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?|[0-9]+(?:\.[0-9]{1,2})?)"),
        ("USD", r"(?:US\$|USD|\$)\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?|[0-9]+(?:\.[0-9]{1,2})?)"),
    ]
    for curr_code, pattern in currency_patterns:
        match = re.search(pattern, raw_text)
        if match:
            try:
                value = float(match.group(1).replace(",", ""))
                if value > 0:
                    return round(value, 2), curr_code
            except ValueError:
                continue
    return None, default_currency


def extract_live_product_info(
    html_text: str, raw_text: str, platform: str, product_id: str, default_currency: str
) -> Tuple[str, Optional[float], str, str]:
    """
    Extracts the real product title, real live price, and detected currency from
    the fetched webpage HTML (JSON-LD, OpenGraph meta tags, embedded JSON),
    falling back to the mobile app's shared text.

    Returns:
        Tuple of (title, raw_price, detected_currency, price_source)
    """
    title: Optional[str] = None
    price: Optional[float] = None
    detected_currency: str = default_currency
    price_source = "unavailable"

    if html_text:
        # --- Strategy A: JSON-LD structured product data (most accurate when available) ---
        ld_matches = re.findall(
            r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            html_text,
            flags=re.DOTALL | re.IGNORECASE,
        )
        for block in ld_matches:
            try:
                data = json.loads(block.strip())
                items = data if isinstance(data, list) else [data]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    if not title and item.get("name"):
                        title = html.unescape(str(item["name"])).strip()
                    offers = item.get("offers")
                    if isinstance(offers, list) and offers:
                        offers = offers[0]
                    if isinstance(offers, dict):
                        raw_p = offers.get("price") or offers.get("lowPrice")
                        if raw_p is not None:
                            val = float(str(raw_p).replace(",", ""))
                            if val > 0:
                                price = round(val, 2)
                                if offers.get("priceCurrency"):
                                    detected_currency = str(offers["priceCurrency"]).upper().strip()
                                price_source = "live_web_jsonld"
                                break
                if price is not None:
                    break
            except (json.JSONDecodeError, ValueError, TypeError):
                continue

        # --- Strategy B: OpenGraph / Meta tags ---
        if not title:
            og_title = re.search(
                r'<meta[^>]+(?:property|name)=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
                html_text,
                flags=re.IGNORECASE,
            )
            if og_title:
                title = html.unescape(og_title.group(1)).strip()

        if not title:
            page_title = re.search(r"<title[^>]*>(.*?)</title>", html_text, flags=re.DOTALL | re.IGNORECASE)
            if page_title:
                cleaned = html.unescape(re.sub(r"\s+", " ", page_title.group(1))).strip()
                if cleaned and not any(w in cleaned.lower() for w in ("login", "captcha", "verify", "just a moment")):
                    title = cleaned

        if price is None:
            meta_price = re.search(
                r'<meta[^>]+(?:property|name)=["\'](?:product:price:amount|og:price:amount)["\'][^>]+content=["\']([0-9.,]+)["\']',
                html_text,
                flags=re.IGNORECASE,
            )
            if meta_price:
                try:
                    val = float(meta_price.group(1).replace(",", ""))
                    if val > 0:
                        price = round(val, 2)
                        price_source = "live_web_meta"
                        meta_curr = re.search(
                            r'<meta[^>]+(?:property|name)=["\'](?:product:price:currency|og:price:currency)["\'][^>]+content=["\']([A-Za-z]{3})["\']',
                            html_text,
                            flags=re.IGNORECASE,
                        )
                        if meta_curr:
                            detected_currency = meta_curr.group(1).upper()
                except ValueError:
                    pass

        # --- Strategy C: Embedded JSON price fields (safer platform-aware patterns) ---
        if price is None:
            # Prefer specific product price keys over generic "price" to avoid grabbing shipping/voucher numbers
            json_price_patterns = [
                r'"salePrice"\s*:\s*"?([0-9]+(?:\.[0-9]{1,2})?)"?',
                r'"discountPrice"\s*:\s*"?([0-9]+(?:\.[0-9]{1,2})?)"?',
                r'"price_min"\s*:\s*([0-9]+)',
                r'"minPrice"\s*:\s*"?([0-9]+(?:\.[0-9]{1,2})?)"?',
                r'"finalPrice"\s*:\s*"?([0-9]+(?:\.[0-9]{1,2})?)"?',
                r'"skuPrice"\s*:\s*"?([0-9]+(?:\.[0-9]{1,2})?)"?',
            ]
            for pat in json_price_patterns:
                m = re.search(pat, html_text)
                if m:
                    try:
                        val = float(m.group(1))
                        # Shopee internal JSON stores prices multiplied by 100,000
                        if platform == "Shopee" and val >= 100_000:
                            val = val / 100_000.0
                        if 1.0 <= val <= 2_000_000:
                            price = round(val, 2)
                            price_source = "live_web_json"
                            break
                    except ValueError:
                        continue

        # --- Strategy C2: Visible rendered text (crucial for JS-rendered pages from ScraperAPI) ---
        if price is None:
            visible_html = re.sub(
                r"<(script|style|noscript)[^>]*>.*?</\1>",
                " ",
                html_text,
                flags=re.DOTALL | re.IGNORECASE,
            )
            visible_text = html.unescape(re.sub(r"<[^>]+>", " ", visible_html))
            vis_price, vis_curr = extract_price_from_text(visible_text, default_currency)
            if vis_price is not None and vis_price >= 1.0:
                price = vis_price
                detected_currency = vis_curr
                price_source = "live_web_rendered"

    # --- Strategy D: Fallback to price included in the mobile app's shared text ---
    if price is None:
        text_price, text_curr = extract_price_from_text(raw_text, default_currency)
        if text_price is not None:
            price = text_price
            detected_currency = text_curr
            price_source = "share_text"

    # Clean up title length for the chart header
    if title:
        title = re.sub(
            r"\s*[\|\-]\s*(Shopee|Lazada|Taobao|Tmall|Pinduoduo|淘宝网|天猫).*$",
            "",
            title,
            flags=re.IGNORECASE,
        ).strip()
        if len(title) > 50:
            title = title[:47] + "..."
    else:
        title = f"{platform} Item #{product_id}"

    return title, price, detected_currency, price_source


# =============================================================================
# 6. REAL PRICE HISTORY STORAGE (ALWAYS IN PHP) & HUGE DISCOUNT ALERTS
# =============================================================================

async def send_discount_alert(
    title: str,
    platform: str,
    old_price_php: float,
    new_price_php: float,
    drop_pct: float,
    resolved_url: str,
) -> None:
    """
    Sends a real-time push notification to your private ntfy.sh channel
    (so both you and your wife get alerted) when a huge discount is detected.
    """
    if not NTFY_TOPIC:
        return

    message = (
        f"🔥 HUGE DISCOUNT ({drop_pct:.1f}% OFF) on {platform}!\n"
        f"{title}\n"
        f"Now: ₱{new_price_php:,.2f} (was ₱{old_price_php:,.2f})"
    )
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            await client.post(
                f"https://ntfy.sh/{urllib.parse.quote(NTFY_TOPIC)}",
                content=message.encode("utf-8"),
                headers={
                    "Title": f"Price Drop Alert: {drop_pct:.0f}% OFF!",
                    "Priority": "high",
                    "Tags": "fire,moneybag",
                    "Click": resolved_url,
                },
            )
    except httpx.HTTPError:
        pass


def record_and_fetch_real_history(
    platform: str,
    product_id: str,
    title: str,
    resolved_url: str,
    live_price_php: Optional[float],
) -> Tuple[str, List[Dict], Optional[float]]:
    """
    Saves ONLY real prices (already converted to PHP) into SQLite and returns
    the product title, chronological price history, and previous price (if any).
    """
    now = datetime.utcnow()
    previous_price: Optional[float] = None

    with get_db() as conn:
        row = conn.execute(
            "SELECT id, title FROM products WHERE platform = ? AND product_id = ?",
            (platform, product_id),
        ).fetchone()

        if row is None:
            cursor = conn.execute(
                """
                INSERT INTO products (platform, product_id, title, resolved_url, currency, created_at)
                VALUES (?, ?, ?, ?, 'PHP', ?)
                """,
                (platform, product_id, title, resolved_url, now.isoformat()),
            )
            product_db_id = cursor.lastrowid
        else:
            product_db_id = row["id"]
            if not title.startswith(f"{platform} Item #") and row["title"] != title:
                conn.execute(
                    "UPDATE products SET title = ?, resolved_url = ?, currency = 'PHP' WHERE id = ?",
                    (title, resolved_url, product_db_id),
                )
            else:
                title = row["title"]

            last_row = conn.execute(
                """
                SELECT price FROM price_history
                WHERE product_db_id = ?
                ORDER BY recorded_at DESC
                LIMIT 1
                """,
                (product_db_id,),
            ).fetchone()
            if last_row:
                previous_price = last_row["price"]

        if live_price_php is not None and live_price_php > 0:
            conn.execute(
                "INSERT INTO price_history (product_db_id, price, recorded_at) VALUES (?, ?, ?)",
                (product_db_id, round(live_price_php, 2), now.isoformat()),
            )

        history_rows = conn.execute(
            """
            SELECT price, recorded_at
            FROM price_history
            WHERE product_db_id = ?
            ORDER BY recorded_at ASC
            """,
            (product_db_id,),
        ).fetchall()

        history = [
            {
                "price": r["price"],
                "date": r["recorded_at"][5:16].replace("T", " "),
            }
            for r in history_rows
        ]

    return title, history, previous_price


# =============================================================================
# 7. QUICKCHART.IO CHART GENERATOR (ALL PRICES IN ₱ PHP)
# =============================================================================

def build_chart_url(
    title: str, history: List[Dict], subtitle: str = "", conversion_note: Optional[str] = None
) -> str:
    """
    Constructs a QuickChart.io URL that renders a sleek, mobile-friendly
    PNG price history chart in Philippine Pesos (₱).
    """
    if not history:
        hint_line = (
            "ScraperAPI is ON, but this app's login wall hid the price."
            if SCRAPER_API_KEY
            else "Add a free SCRAPER_API_KEY in Render to bypass."
        )
        chart_config = {
            "type": "bar",
            "data": {
                "labels": ["Blocked by App Anti-Bot"],
                "datasets": [{"label": "No fake data shown", "data": [0]}],
            },
            "options": {
                "plugins": {
                    "title": {
                        "display": True,
                        "text": [
                            title,
                            "Could not auto-read live price (anti-bot block).",
                            hint_line,
                        ],
                        "color": "#FBBF24",
                        "font": {"size": 15, "weight": "bold"},
                    },
                    "legend": {"display": False},
                },
                "scales": {"x": {"display": False}, "y": {"display": False}},
            },
        }
        encoded_config = urllib.parse.quote(json.dumps(chart_config))
        return f"https://quickchart.io/chart?c={encoded_config}&w=600&h=300&bkg=%23111827&v=4"

    labels = [point["date"] for point in history]
    prices = [point["price"] for point in history]

    title_lines = [title]
    if subtitle:
        title_lines.append(subtitle)
    if conversion_note:
        title_lines.append(f"({conversion_note})")

    chart_config = {
        "type": "line",
        "data": {
            "labels": labels,
            "datasets": [
                {
                    "label": "Real Price (PHP ₱)",
                    "data": prices,
                    "fill": True,
                    "backgroundColor": "rgba(16, 185, 129, 0.18)",
                    "borderColor": "rgb(16, 185, 129)",
                    "borderWidth": 3,
                    "pointBackgroundColor": "rgb(255, 255, 255)",
                    "pointBorderColor": "rgb(16, 185, 129)",
                    "pointRadius": 5,
                    "tension": 0.25,
                }
            ],
        },
        "options": {
            "plugins": {
                "title": {
                    "display": True,
                    "text": title_lines,
                    "color": "#F9FAFB",
                    "font": {"size": 14, "weight": "bold"},
                },
                "legend": {
                    "labels": {"color": "#D1D5DB"},
                },
            },
            "scales": {
                "x": {
                    "ticks": {"color": "#9CA3AF"},
                    "grid": {"color": "rgba(255,255,255,0.08)"},
                },
                "y": {
                    "ticks": {"color": "#9CA3AF"},
                    "grid": {"color": "rgba(255,255,255,0.08)"},
                },
            },
        },
    }

    encoded_config = urllib.parse.quote(json.dumps(chart_config))
    return (
        f"https://quickchart.io/chart"
        f"?c={encoded_config}&w=600&h=380&bkg=%23111827&v=4"
    )


# =============================================================================
# 8. API ENDPOINTS
# =============================================================================

@app.get("/")
async def health_check():
    """Health check endpoint showing server status and current CNY -> PHP rate."""
    rates = await get_php_exchange_rates()
    return {
        "status": "online",
        "version": "2.2.0 (All Prices in Philippine Pesos ₱ + JS Render)",
        "service": "iPhone 13 Price History Tracker",
        "display_currency": "PHP",
        "live_cny_to_php_rate": rates.get("CNY"),
        "supported_platforms": ["Shopee", "Lazada", "Taobao", "Pinduoduo"],
        "scraper_api_enabled": bool(SCRAPER_API_KEY),
        "ntfy_alerts_enabled": bool(NTFY_TOPIC),
        "docs": "/docs",
    }


@app.post("/check-price", response_model=PriceCheckResponse)
async def check_price(payload: ShareRequest):
    """
    Main endpoint called by the iPhone 13 Apple Shortcut.
    Extracts the real live price, converts it to Philippine Pesos (PHP),
    records it (no fake data), triggers huge discount alerts if configured,
    and returns a real price history chart.
    """
    raw_text = payload.raw_text.strip()
    if not raw_text:
        raise HTTPException(status_code=400, detail="Shared text cannot be empty.")

    try:
        # 1. Extract URL or Taokouling from raw share text
        extracted_url = extract_url(raw_text)
        tkl = extract_taokouling(raw_text)

        if not extracted_url and not tkl:
            raise HTTPException(
                status_code=400,
                detail="No valid shopping URL or Taobao Taokouling found in the shared text.",
            )

        # 2. Follow redirects and fetch the live product page HTML
        if extracted_url:
            resolved_url, html_text = await fetch_page_and_resolve(extracted_url)
        else:
            resolved_url, html_text = f"taokouling://{tkl}", ""

        # 3. Identify platform, product ID, and native currency
        platform, product_id, default_currency = identify_platform_and_id(resolved_url, raw_text)

        # Build a clean canonical product URL for Shopee so we never scrape the homepage/login wall
        canonical_url = resolved_url
        if platform == "Shopee" and "_" in product_id:
            shop_id, item_id = product_id.split("_", 1)
            if shop_id.isdigit() and item_id.isdigit():
                canonical_url = f"https://shopee.ph/product/{shop_id}/{item_id}"
                resolved_url = canonical_url

        # 4. Extract real title, raw live price, and detected currency
        title, raw_price, detected_currency, price_source = extract_live_product_info(
            html_text=html_text,
            raw_text=raw_text,
            platform=platform,
            product_id=product_id,
            default_currency=default_currency,
        )

        # 4a. For Shopee, try the fast social-preview metadata first if price wasn't found
        if raw_price is None and platform == "Shopee":
            preview_html = await fetch_shopee_preview(canonical_url)
            if preview_html:
                title, raw_price, detected_currency, price_source = extract_live_product_info(
                    html_text=preview_html,
                    raw_text=raw_text,
                    platform=platform,
                    product_id=product_id,
                    default_currency=default_currency,
                )

        # 4b. If no price was found yet and ScraperAPI is configured, retry with JS rendering
        if raw_price is None and SCRAPER_API_KEY and extracted_url:
            # Avoid sending a captcha/login redirect URL to ScraperAPI; use canonical or original link
            if any(w in canonical_url.lower() for w in ("verify", "captcha", "login")):
                target_url = extracted_url
            else:
                target_url = canonical_url

            rendered_html = await fetch_via_scraperapi(target_url, platform)
            if rendered_html:
                title, raw_price, detected_currency, price_source = extract_live_product_info(
                    html_text=rendered_html,
                    raw_text=raw_text,
                    platform=platform,
                    product_id=product_id,
                    default_currency=default_currency,
                )

        # Allow manual_price override (assumed already in PHP)
        live_price_php: Optional[float] = None
        conversion_note: Optional[str] = None

        if payload.manual_price is not None and payload.manual_price > 0:
            live_price_php = round(payload.manual_price, 2)
            price_source = "manual_input"
        elif raw_price is not None and raw_price > 0:
            live_price_php, conversion_note = await convert_to_php(raw_price, detected_currency)

        # 5. Record real PHP price & fetch genuine history
        title, history, previous_price = record_and_fetch_real_history(
            platform=platform,
            product_id=product_id,
            title=title,
            resolved_url=resolved_url,
            live_price_php=live_price_php,
        )

        # 6. Compute real PHP stats and check for huge discounts
        if not history:
            status_badge = "⚠️ Blocked by anti-bot — could not read live price."
            chart_url = build_chart_url(title, [])
            return PriceCheckResponse(
                platform=platform,
                product_id=product_id,
                title=title,
                resolved_url=resolved_url,
                currency="PHP",
                current_price=None,
                lowest_price=None,
                highest_price=None,
                status_badge=status_badge,
                summary_text=f"{platform} | {status_badge}",
                chart_url=chart_url,
                history_points=0,
                price_source=price_source,
                original_price_note=None,
            )

        prices = [h["price"] for h in history]
        current_price = prices[-1]
        lowest_price = min(prices)
        highest_price = max(prices)

        if len(prices) == 1:
            status_badge = f"📌 Real Price: ₱{current_price:,.2f} (1st check)"
        elif previous_price and current_price < previous_price:
            drop_pct = ((previous_price - current_price) / previous_price) * 100
            if drop_pct >= DISCOUNT_ALERT_PERCENT:
                status_badge = f"🔥 HUGE DISCOUNT! Down {drop_pct:.1f}% (₱{current_price:,.2f})"
                await send_discount_alert(
                    title=title,
                    platform=platform,
                    old_price_php=previous_price,
                    new_price_php=current_price,
                    drop_pct=drop_pct,
                    resolved_url=resolved_url,
                )
            elif current_price <= lowest_price:
                status_badge = f"🔥 New All-Time Low! ₱{current_price:,.2f}"
            else:
                status_badge = f"📉 Dropped {drop_pct:.1f}% (₱{current_price:,.2f})"
        elif current_price <= lowest_price:
            status_badge = f"✅ Lowest Recorded: ₱{current_price:,.2f}"
        else:
            diff_pct = round(((current_price - lowest_price) / lowest_price) * 100, 1)
            status_badge = f"⏳ {diff_pct}% above lowest (₱{lowest_price:,.2f})"

        # 7. Build chart URL and human-readable summary in PHP
        chart_url = build_chart_url(
            title=title,
            history=history,
            subtitle=status_badge,
            conversion_note=conversion_note,
        )
        summary_text = (
            f"{platform} | {status_badge}\n"
            f"Current: ₱{current_price:,.2f}\n"
            f"Lowest: ₱{lowest_price:,.2f} | Highest: ₱{highest_price:,.2f}"
        )

        return PriceCheckResponse(
            platform=platform,
            product_id=product_id,
            title=title,
            resolved_url=resolved_url,
            currency="PHP",
            current_price=current_price,
            lowest_price=lowest_price,
            highest_price=highest_price,
            status_badge=status_badge,
            summary_text=summary_text,
            chart_url=chart_url,
            history_points=len(history),
            price_source=price_source,
            original_price_note=conversion_note,
        )

    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to process product link: {str(exc)}",
        )


@app.post("/check-price/chart")
async def check_price_chart(payload: ShareRequest):
    """
    Shortcut-friendly endpoint: directly returns the rendered PNG chart image
    so iPhone Quick Look displays it immediately without extra Shortcut steps.
    """
    result = await check_price(payload)

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            img_resp = await client.get(result.chart_url)
            if img_resp.status_code == 200:
                return Response(content=img_resp.content, media_type="image/png")
    except httpx.HTTPError:
        pass

    return RedirectResponse(url=result.chart_url, status_code=303)
