"""
iPhone 13 Price History Tracker - Phase 1 Backend (FastAPI)
===========================================================
Supports: Shopee, Lazada, Taobao (including Taokouling), and Pinduoduo.

Quick Start:
    1. Install dependencies:
       pip install fastapi uvicorn httpx pydantic

    2. Run the server:
       uvicorn main:app --host 0.0.0.0 --port 8000 --reload

    3. Test interactive API docs in your browser:
       http://localhost:8000/docs
"""

import hashlib
import json
import random
import re
import sqlite3
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

# =============================================================================
# 1. APP & DATABASE CONFIGURATION
# =============================================================================

app = FastAPI(
    title="iPhone Price History Tracker API",
    description="Parses share links from Shopee, Lazada, Taobao, and Pinduoduo and returns price history charts.",
    version="1.0.0",
)

DB_PATH = "price_tracker.db"

# Realistic mobile headers to help unshorten mobile app share links reliably
MOBILE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
}


@contextmanager
def get_db():
    """Context manager for safe SQLite database connections."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Initializes the local SQLite database tables if they do not exist."""
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                product_id TEXT NOT NULL,
                title TEXT,
                resolved_url TEXT,
                currency TEXT DEFAULT 'PHP',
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
                FOREIGN KEY(product_db_id) REFERENCES products(id)
            )
            """
        )


# Initialize database tables when the server starts
init_db()


# =============================================================================
# 2. REQUEST & RESPONSE MODELS
# =============================================================================

class ShareRequest(BaseModel):
    """Payload sent from the iPhone 13 Apple Shortcut."""
    raw_text: str = Field(
        ...,
        description="The raw text or URL shared from Shopee, Lazada, Taobao, or Pinduoduo.",
        examples=["Check out this item on Shopee! https://s.shopee.ph/12345abc"],
    )
    manual_price: Optional[float] = Field(
        default=None,
        description="Optional: manually log a specific price for testing or tracking.",
    )


class PriceCheckResponse(BaseModel):
    """Structured response returned to the iPhone Shortcut."""
    platform: str
    product_id: str
    title: str
    resolved_url: str
    currency: str
    current_price: float
    lowest_price: float
    highest_price: float
    status_badge: str
    summary_text: str
    chart_url: str
    history_points: int


# =============================================================================
# 3. LINK EXTRACTION & PLATFORM PARSING
# =============================================================================

def extract_url(raw_text: str) -> Optional[str]:
    """Extracts the first HTTP/HTTPS URL from messy mobile app share text."""
    url_pattern = re.compile(r"https?://[^\s\u4e00-\u9fff\"'<>]+")
    match = url_pattern.search(raw_text)
    if match:
        # Strip trailing punctuation that apps sometimes append
        return match.group(0).rstrip(".,!?;:)")
    return None


def extract_taokouling(raw_text: str) -> Optional[str]:
    """
    Detects Taobao/Tmall 'Taokouling' (淘口令) tokens such as:
    ￥AbCd1234Ef￥, ₤AbCd1234Ef₤, €AbCd1234Ef€, or (AbCd1234Ef)/.
    """
    tkl_pattern = re.compile(r"([￥¥$€₤₴₳¢¤][A-Za-z0-9]{8,15}[￥¥$€₤₴₳¢¤])")
    match = tkl_pattern.search(raw_text)
    if match:
        return match.group(1)
    return None


async def unshorten_url(short_url: str) -> str:
    """
    Follows HTTP redirects to convert short mobile links (e.g., s.shopee.ph,
    s.lazada.com.ph, e.tb.cn) into their full canonical product URLs.
    """
    try:
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=10.0,
            headers=MOBILE_HEADERS,
        ) as client:
            response = await client.get(short_url)
            return str(response.url)
    except httpx.HTTPError:
        # If the platform blocks the redirect request, fall back to original URL
        return short_url


def identify_platform_and_id(
    resolved_url: str, raw_text: str
) -> Tuple[str, str, str]:
    """
    Identifies the shopping platform, extracts the unique product ID,
    and determines the default currency.

    Returns:
        Tuple of (platform, product_id, currency)
    """
    lower_url = resolved_url.lower()
    parsed = urllib.parse.urlparse(resolved_url)
    query_params = urllib.parse.parse_qs(parsed.query)

    # --- 1. SHOPEE ---
    if "shopee" in lower_url or "shp.ee" in lower_url:
        # Format A: ...-i.{shop_id}.{item_id}
        match_dash = re.search(r"-i\.(\d+)\.(\d+)", resolved_url)
        if match_dash:
            return "Shopee", f"{match_dash.group(1)}_{match_dash.group(2)}", "PHP"

        # Format B: /product/{shop_id}/{item_id}
        match_prod = re.search(r"/product/(\d+)/(\d+)", resolved_url)
        if match_prod:
            return "Shopee", f"{match_prod.group(1)}_{match_prod.group(2)}", "PHP"

        # Fallback: hash the short URL so it can still be tracked uniquely
        fallback_id = hashlib.md5(resolved_url.encode()).hexdigest()[:10]
        return "Shopee", f"link_{fallback_id}", "PHP"

    # --- 2. LAZADA ---
    if "lazada" in lower_url:
        # Format: ...-i123456789-s987654321.html or ...-i123456789.html
        match_laz = re.search(r"-i(\d+)", resolved_url)
        if match_laz:
            return "Lazada", match_laz.group(1), "PHP"

        fallback_id = hashlib.md5(resolved_url.encode()).hexdigest()[:10]
        return "Lazada", f"link_{fallback_id}", "PHP"

    # --- 3. TAOBAO / TMALL ---
    if (
        "taobao.com" in lower_url
        or "tmall.com" in lower_url
        or "tb.cn" in lower_url
        or extract_taokouling(raw_text) is not None
    ):
        # Standard Taobao/Tmall query param ?id=123456789
        if "id" in query_params and query_params["id"]:
            return "Taobao", query_params["id"][0], "CNY"

        # If it's a Taokouling without a resolved numeric ID yet
        tkl = extract_taokouling(raw_text)
        if tkl:
            clean_tkl = re.sub(r"[^A-Za-z0-9]", "", tkl)
            return "Taobao", f"tkl_{clean_tkl}", "CNY"

        fallback_id = hashlib.md5(resolved_url.encode()).hexdigest()[:10]
        return "Taobao", f"link_{fallback_id}", "CNY"

    # --- 4. PINDUODUO ---
    if "pinduoduo.com" in lower_url or "yangkeduo.com" in lower_url:
        if "goods_id" in query_params and query_params["goods_id"]:
            return "Pinduoduo", query_params["goods_id"][0], "CNY"

        match_pdd = re.search(r"goods_id=(\d+)", resolved_url)
        if match_pdd:
            return "Pinduoduo", match_pdd.group(1), "CNY"

        fallback_id = hashlib.md5(resolved_url.encode()).hexdigest()[:10]
        return "Pinduoduo", f"link_{fallback_id}", "CNY"

    # --- UNKNOWN PLATFORM ---
    fallback_id = hashlib.md5((resolved_url or raw_text).encode()).hexdigest()[:10]
    return "Unknown", fallback_id, "PHP"


# =============================================================================
# 4. PRICE HISTORY STORAGE & DEMO DATA (PHASE 1)
# =============================================================================

def get_or_create_product_history(
    platform: str,
    product_id: str,
    resolved_url: str,
    currency: str,
    manual_price: Optional[float] = None,
) -> Tuple[str, List[Dict]]:
    """
    Retrieves price history for a product from SQLite.
    For Phase 1 testing: if a product is checked for the very first time,
    it seeds 7 days of realistic demo price history so your iPhone Shortcut
    immediately renders a complete chart.
    (In Phase 2, we replace the demo price generator with live Affiliate API calls.)
    """
    now = datetime.utcnow()
    title = f"{platform} Item #{product_id}"

    with get_db() as conn:
        row = conn.execute(
            "SELECT id, title FROM products WHERE platform = ? AND product_id = ?",
            (platform, product_id),
        ).fetchone()

        if row is None:
            # Insert new product
            cursor = conn.execute(
                """
                INSERT INTO products (platform, product_id, title, resolved_url, currency, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (platform, product_id, title, resolved_url, currency, now.isoformat()),
            )
            product_db_id = cursor.lastrowid

            # Generate deterministic base price for Phase 1 demo
            seed_val = int(hashlib.md5(product_id.encode()).hexdigest()[:6], 16)
            rng = random.Random(seed_val)
            base_price = manual_price if manual_price else float(rng.randint(180, 2500))

            # Seed 7 days of demo historical points
            for days_ago in range(6, 0, -1):
                day_ts = (now - timedelta(days=days_ago)).isoformat()
                fluctuation = rng.uniform(0.92, 1.15)
                hist_price = round(base_price * fluctuation, 2)
                conn.execute(
                    "INSERT INTO price_history (product_db_id, price, recorded_at) VALUES (?, ?, ?)",
                    (product_db_id, hist_price, day_ts),
                )

            # Log today's price
            conn.execute(
                "INSERT INTO price_history (product_db_id, price, recorded_at) VALUES (?, ?, ?)",
                (product_db_id, round(base_price, 2), now.isoformat()),
            )
        else:
            product_db_id = row["id"]
            title = row["title"]
            # If user supplied a new manual price, record it
            if manual_price is not None:
                conn.execute(
                    "INSERT INTO price_history (product_db_id, price, recorded_at) VALUES (?, ?, ?)",
                    (product_db_id, round(manual_price, 2), now.isoformat()),
                )

        # Fetch complete chronological price history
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
                "date": r["recorded_at"][5:10],  # Format: MM-DD
            }
            for r in history_rows
        ]

    return title, history


# =============================================================================
# 5. QUICKCHART.IO CHART GENERATOR
# =============================================================================

def build_chart_url(
    title: str, currency: str, history: List[Dict]
) -> str:
    """
    Constructs a QuickChart.io URL that renders a sleek, mobile-friendly
    PNG price history chart for iOS Quick Look.
    """
    labels = [point["date"] for point in history]
    prices = [point["price"] for point in history]

    chart_config = {
        "type": "line",
        "data": {
            "labels": labels,
            "datasets": [
                {
                    "label": f"Price ({currency})",
                    "data": prices,
                    "fill": True,
                    "backgroundColor": "rgba(16, 185, 129, 0.18)",
                    "borderColor": "rgb(16, 185, 129)",
                    "borderWidth": 3,
                    "pointBackgroundColor": "rgb(255, 255, 255)",
                    "pointBorderColor": "rgb(16, 185, 129)",
                    "pointRadius": 4,
                    "tension": 0.3,
                }
            ],
        },
        "options": {
            "plugins": {
                "title": {
                    "display": True,
                    "text": title,
                    "color": "#F9FAFB",
                    "font": {"size": 16, "weight": "bold"},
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
        "service": "iPhone 13 Price History Tracker",
        "supported_platforms": ["Shopee", "Lazada", "Taobao", "Pinduoduo"],
        "docs": "/docs",
    }


@app.post("/check-price", response_model=PriceCheckResponse)
async def check_price(payload: ShareRequest):
    """
    Main endpoint called by the iPhone 13 Apple Shortcut.
    Accepts raw shared text/URL, parses the platform & ID, logs/fetches history,
    and returns a summary + QuickChart image URL.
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

        # 2. Follow redirects to get the canonical product URL
        resolved_url = await unshorten_url(extracted_url) if extracted_url else f"taokouling://{tkl}"

        # 3. Identify platform and product ID
        platform, product_id, currency = identify_platform_and_id(resolved_url, raw_text)

        # 4. Fetch (or initialize) price history from SQLite
        title, history = get_or_create_product_history(
            platform=platform,
            product_id=product_id,
            resolved_url=resolved_url,
            currency=currency,
            manual_price=payload.manual_price,
        )

        # 5. Compute stats
        prices = [h["price"] for h in history]
        current_price = prices[-1]
        lowest_price = min(prices)
        highest_price = max(prices)

        if current_price <= lowest_price:
            status_badge = "🔥 All-Time Low! Great time to buy."
        elif current_price <= lowest_price * 1.05:
            status_badge = "✅ Near Lowest Price."
        else:
            diff_pct = round(((current_price - lowest_price) / lowest_price) * 100, 1)
            status_badge = f"⏳ {diff_pct}% above lowest recorded price."

        # 6. Build chart URL and human-readable iOS notification summary
        chart_url = build_chart_url(title, currency, history)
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
        )

    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to process product link: {str(exc)}",
        )


@app.post("/check-price/chart")
async def check_price_chart_redirect(payload: ShareRequest):
    """
    Convenience endpoint that redirects directly to the PNG chart image.
    Useful if you want an ultra-simple 2-step Apple Shortcut.
    """
    result = await check_price(payload)
    return RedirectResponse(url=result.chart_url, status_code=303)


@app.get("/tracked")
async def list_tracked_products():
    """Returns all products currently saved in your local database."""
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT p.platform, p.product_id, p.title, p.currency, p.resolved_url,
                   MIN(h.price) AS lowest_price,
                   MAX(h.price) AS highest_price,
                   COUNT(h.id) AS data_points
            FROM products p
            LEFT JOIN price_history h ON p.id = h.product_db_id
            GROUP BY p.id
            ORDER BY p.created_at DESC
            """
        ).fetchall()

    return {"count": len(rows), "products": [dict(r) for r in rows]}
