# ... existing code ...
import hashlib
import html
import json
import os
import re
import sqlite3
import urllib.parse
from contextlib import contextmanager
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import httpx
# ... existing code ...
app = FastAPI(
    title="iPhone Price History Tracker API",
    description="Parses share links from Shopee, Lazada, Taobao, and Pinduoduo and tracks real live prices.",
    version="2.0.0",
)

DB_PATH = "price_tracker.db"

# Optional environment variables you can add in Render later:
# - SCRAPER_API_KEY: Free key from scraperapi.com to bypass Shopee/Lazada anti-bot blocks
# - NTFY_TOPIC: A secret channel name on ntfy.sh to send huge discount alerts to you & your wife
# - DISCOUNT_ALERT_PERCENT: Minimum % price drop to trigger an alert (default: 15%)
SCRAPER_API_KEY = os.getenv("SCRAPER_API_KEY", "").strip()
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "").strip()
DISCOUNT_ALERT_PERCENT = float(os.getenv("DISCOUNT_ALERT_PERCENT", "15"))

# Realistic mobile headers to help unshorten mobile app share links reliably
# ... existing code ...
class PriceCheckResponse(BaseModel):
    """Structured response returned to the iPhone Shortcut."""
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


# =============================================================================
# 3. LINK EXTRACTION, LIVE FETCHING & PLATFORM PARSING
# =============================================================================
# ... existing code ...
async def fetch_page_and_resolve(short_url: str) -> Tuple[str, str]:
    """
    Follows HTTP redirects to convert short mobile links into full product URLs
    and returns both the resolved URL and the HTML content.
    If the site blocks the request and SCRAPER_API_KEY is configured, retries via ScraperAPI.
    """
    resolved_url = short_url
    html_text = ""

    try:
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=12.0,
            headers=MOBILE_HEADERS,
        ) as client:
            response = await client.get(short_url)
            resolved_url = str(response.url)
            if response.status_code == 200:
                html_text = response.text
    except httpx.HTTPError:
        pass

    # Detect common anti-bot / captcha walls
    blocked_markers = ("captcha", "verify", "punish", "robot", "access denied")
    looks_blocked = (
        not html_text
        or len(html_text) < 1500
        or any(marker in html_text.lower()[:3000] for marker in blocked_markers)
    )

    # Optional automatic fallback using ScraperAPI (free tier supported)
    if looks_blocked and SCRAPER_API_KEY:
        try:
            proxy_url = (
                f"https://api.scraperapi.com/"
                f"?api_key={urllib.parse.quote(SCRAPER_API_KEY)}"
                f"&url={urllib.parse.quote(resolved_url, safe='')}"
            )
            async with httpx.AsyncClient(timeout=25.0) as client:
                proxy_resp = await client.get(proxy_url)
                if proxy_resp.status_code == 200 and len(proxy_resp.text) > 1500:
                    html_text = proxy_resp.text
        except httpx.HTTPError:
            pass

    return resolved_url, html_text


def extract_price_from_text(raw_text: str) -> Optional[float]:
    """
    Extracts a real price directly from the app's shared text if present
    (e.g., '₱1,299.00', 'PHP 499', '¥89.50').
    """
    patterns = [
        r"(?:₱|PHP|Php|¥|￥|RMB|CNY|RM|SGD|\$)\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?|[0-9]+(?:\.[0-9]{1,2})?)",
    ]
    for pattern in patterns:
        match = re.search(pattern, raw_text)
        if match:
            try:
                value = float(match.group(1).replace(",", ""))
                if value > 0:
                    return round(value, 2)
            except ValueError:
                continue
    return None


def extract_live_product_info(
    html_text: str, raw_text: str, platform: str, product_id: str
) -> Tuple[str, Optional[float], str]:
    """
    Extracts the real product title and real live price from the fetched webpage HTML
    (using JSON-LD, OpenGraph meta tags, and embedded JSON), falling back to share text.

    Returns:
        Tuple of (title, price, price_source)
    """
    title: Optional[str] = None
    price: Optional[float] = None
    price_source = "unavailable"

    if html_text:
        # --- Strategy A: JSON-LD structured product data (very reliable on Lazada & web stores) ---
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
                # Ignore generic anti-bot or login titles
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
                except ValueError:
                    pass

        # --- Strategy C: Embedded JSON price fields (Shopee / Lazada / Taobao / PDD) ---
        if price is None:
            json_price_patterns = [
                r'"salePrice"\s*:\s*"?([0-9]+(?:\.[0-9]{1,2})?)"?',
                r'"price_min"\s*:\s*([0-9]+)',
                r'"minPrice"\s*:\s*"?([0-9]+(?:\.[0-9]{1,2})?)"?',
                r'"price"\s*:\s*"?([0-9]+(?:\.[0-9]{1,2})?)"?',
            ]
            for pat in json_price_patterns:
                m = re.search(pat, html_text)
                if m:
                    try:
                        val = float(m.group(1))
                        # Shopee internal APIs sometimes multiply prices by 100,000
                        if platform == "Shopee" and val > 10_000_000:
                            val = val / 100_000.0
                        if 0.5 <= val <= 5_000_000:
                            price = round(val, 2)
                            price_source = "live_web_json"
                            break
                    except ValueError:
                        continue

    # --- Strategy D: Fallback to price included in the mobile app's shared text ---
    if price is None:
        text_price = extract_price_from_text(raw_text)
        if text_price is not None:
            price = text_price
            price_source = "share_text"

    # Clean up title length for the chart header
    if title:
        title = re.sub(r"\s*[\|\-]\s*(Shopee|Lazada|Taobao|Tmall|Pinduoduo).*$", "", title, flags=re.IGNORECASE).strip()
        if len(title) > 52:
            title = title[:49] + "..."
    else:
        title = f"{platform} Item #{product_id}"

    return title, price, price_source
# ... existing code ...
    # --- UNKNOWN PLATFORM ---
    fallback_id = hashlib.md5((resolved_url or raw_text).encode()).hexdigest()[:10]
    return "Unknown", fallback_id, "PHP"


# =============================================================================
# 4. REAL PRICE HISTORY STORAGE & HUGE DISCOUNT ALERTS
# =============================================================================

async def send_discount_alert(
    title: str,
    platform: str,
    currency: str,
    old_price: float,
    new_price: float,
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
        f"Now: {currency} {new_price:,.2f} (was {currency} {old_price:,.2f})"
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
    currency: str,
    live_price: Optional[float],
) -> Tuple[str, List[Dict], Optional[float]]:
    """
    Saves ONLY real prices into SQLite (no fake demo data) and returns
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
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (platform, product_id, title, resolved_url, currency, now.isoformat()),
            )
            product_db_id = cursor.lastrowid
        else:
            product_db_id = row["id"]
            # Update title if we fetched a better real title than the generic placeholder
            if not title.startswith(f"{platform} Item #") and row["title"] != title:
                conn.execute(
                    "UPDATE products SET title = ?, resolved_url = ? WHERE id = ?",
                    (title, resolved_url, product_db_id),
                )
            else:
                title = row["title"]

            # Fetch the most recent previous price to detect drops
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

        # Record the real live price if we obtained one
        if live_price is not None and live_price > 0:
            conn.execute(
                "INSERT INTO price_history (product_db_id, price, recorded_at) VALUES (?, ?, ?)",
                (product_db_id, round(live_price, 2), now.isoformat()),
            )

        # Fetch complete chronological real price history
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
                "date": r["recorded_at"][5:16].replace("T", " "),  # Format: MM-DD HH:MM
            }
            for r in history_rows
        ]

    return title, history, previous_price


# =============================================================================
# 5. QUICKCHART.IO CHART GENERATOR
# =============================================================================

def build_chart_url(
    title: str, currency: str, history: List[Dict], subtitle: str = ""
) -> str:
    """
    Constructs a QuickChart.io URL that renders a sleek, mobile-friendly
    PNG price history chart (or an honest status card if blocked by anti-bot).
    """
    if not history:
        # Honest fallback card when a platform blocks the server with a captcha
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
                            "Add a free SCRAPER_API_KEY in Render to bypass.",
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
    title_lines = [title, subtitle] if subtitle else [title]

    chart_config = {
        "type": "line",
        "data": {
            "labels": labels,
            "datasets": [
                {
                    "label": f"Real Price ({currency})",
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
                    "font": {"size": 15, "weight": "bold"},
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
        f"?c={encoded_config}&w=600&h=360&bkg=%23111827&v=4"
    )


# =============================================================================
# 6. API ENDPOINTS
# =============================================================================

@app.get("/")
async def health_check():
    """Health check endpoint to verify the server is live."""
    return {
        "status": "online",
        "version": "2.0.0 (Real Live Prices)",
        "service": "iPhone 13 Price History Tracker",
        "supported_platforms": ["Shopee", "Lazada", "Taobao", "Pinduoduo"],
        "scraper_api_enabled": bool(SCRAPER_API_KEY),
        "ntfy_alerts_enabled": bool(NTFY_TOPIC),
        "docs": "/docs",
    }


@app.post("/check-price", response_model=PriceCheckResponse)
async def check_price(payload: ShareRequest):
    """
    Main endpoint called by the iPhone 13 Apple Shortcut.
    Extracts the real live price, records it (no fake data), triggers huge discount
    alerts if configured, and returns a real price history chart.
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

        # 3. Identify platform and product ID
        platform, product_id, currency = identify_platform_and_id(resolved_url, raw_text)

        # 4. Extract real title and real live price
        title, live_price, price_source = extract_live_product_info(
            html_text=html_text,
            raw_text=raw_text,
            platform=platform,
            product_id=product_id,
        )

        # Allow manual_price override if provided
        if payload.manual_price is not None and payload.manual_price > 0:
            live_price = round(payload.manual_price, 2)
            price_source = "manual_input"

        # 5. Record real price & fetch genuine history
        title, history, previous_price = record_and_fetch_real_history(
            platform=platform,
            product_id=product_id,
            title=title,
            resolved_url=resolved_url,
            currency=currency,
            live_price=live_price,
        )

        # 6. Compute real stats and check for huge discounts
        if not history:
            status_badge = "⚠️ Blocked by anti-bot — could not read live price."
            chart_url = build_chart_url(title, currency, [])
            return PriceCheckResponse(
                platform=platform,
                product_id=product_id,
                title=title,
                resolved_url=resolved_url,
                currency=currency,
                current_price=None,
                lowest_price=None,
                highest_price=None,
                status_badge=status_badge,
                summary_text=f"{platform} | {status_badge}",
                chart_url=chart_url,
                history_points=0,
                price_source=price_source,
            )

        prices = [h["price"] for h in history]
        current_price = prices[-1]
        lowest_price = min(prices)
        highest_price = max(prices)

        if len(prices) == 1:
            status_badge = f"📌 Real Price Logged: {currency} {current_price:,.2f} (1st check)"
        elif previous_price and current_price < previous_price:
            drop_pct = ((previous_price - current_price) / previous_price) * 100
            if drop_pct >= DISCOUNT_ALERT_PERCENT:
                status_badge = f"🔥 HUGE DISCOUNT! Down {drop_pct:.1f}% ({currency} {current_price:,.2f})"
                await send_discount_alert(
                    title=title,
                    platform=platform,
                    currency=currency,
                    old_price=previous_price,
                    new_price=current_price,
                    drop_pct=drop_pct,
                    resolved_url=resolved_url,
                )
            elif current_price <= lowest_price:
                status_badge = f"🔥 New All-Time Low! ({currency} {current_price:,.2f})"
            else:
                status_badge = f"📉 Dropped {drop_pct:.1f}% ({currency} {current_price:,.2f})"
        elif current_price <= lowest_price:
            status_badge = f"✅ Lowest Recorded Price ({currency} {current_price:,.2f})"
        else:
            diff_pct = round(((current_price - lowest_price) / lowest_price) * 100, 1)
            status_badge = f"⏳ {diff_pct}% above lowest ({currency} {lowest_price:,.2f})"

        # 7. Build chart URL and human-readable summary
        chart_url = build_chart_url(title, currency, history, subtitle=status_badge)
        summary_text = (
            f"{platform} | {status_badge}\n"
            f"Current: {currency} {current_price:,.2f}\n"
            f"Lowest: {currency} {lowest_price:,.2f} | Highest: {currency} {highest_price:,.2f}"
        )

        return PriceCheckResponse(
            platform=platform,
            product_id=product_id,
            title=title,
            resolved_url=resolved_url,
            currency=currency,
            current_price=current_price,
            lowest_price=lowest_price,
            highest_price=highest_price,
            status_badge=status_badge,
            summary_text=summary_text,
            chart_url=chart_url,
            history_points=len(history),
            price_source=price_source,
        )

    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to process product link: {str(exc)}",
        )
# ... existing code ...
