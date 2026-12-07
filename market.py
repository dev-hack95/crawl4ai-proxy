"""
stock-crawler.py
FastAPI service that fetches (or serves from cache) markdown content for URLs.

Caching policy:
- Non-volatile URLs: cached in Postgres, valid for CACHE_TTL_DAYS (default 14)
  after last_accessed. Cache re-hit bumps last_accessed.
- Volatile URLs (Yahoo / stock-related — Indian & US): NEVER cached, always
  re-scraped on every request.

Stock classification:
1. Stock-only sites (India + US) -> always volatile (host match)
2. General-news sites -> volatile only on market/stock paths
3. Keyword fallback -> whole URL substring match

Run:
    uvicorn stock_crawler:app --host 0.0.0.0 --port 8000
"""

import os
import sys
import re
import asyncio
import logging
import hashlib
from contextlib import asynccontextmanager
from typing import List, Optional
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel
from psycopg_pool import AsyncConnectionPool
from psycopg.rows import dict_row

load_dotenv()
logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("main")

# ---------------- Config ----------------
CRAWL4AI_URL = os.environ.get("CRAWL4AI_URL", "http://127.0.0.1:11235/md")
PROXY_API_KEY = os.environ.get("PROXY_API_KEY", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://user:pass@localhost:5432/crawldb")

CACHE_TTL_DAYS = int(os.environ.get("CACHE_TTL_DAYS", "14"))
CACHE_TTL_SECONDS = int(os.environ.get("CACHE_TTL_SECONDS", str(CACHE_TTL_DAYS * 24 * 3600)))
CONTENT_TYPE = "markdown"
MAX_CONCURRENCY = int(os.environ.get("MAX_CONCURRENCY", "5"))
MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "2"))
MIN_CONTENT_LEN = int(os.environ.get("MIN_CONTENT_LEN", "100"))

# ---------------- Volatile (stock-related) classification ----------------

# 1) Stock-only sites -> ALWAYS volatile.
#    Label = "IN" (India), "US", or "IN+US" (host covers both).
STOCK_HOST_MARKETS = [
    # --- Indian sites ---
    ("moneycontrol.com",          "IN+US"),   # covers /india/ + /us-markets/
    ("nseindia.com",              "IN"),
    ("bseindia.com",              "IN"),
    ("screener.in",               "IN"),
    ("stockedge.com",             "IN"),
    ("tikr.co.in",                "IN"),
    # --- US sites ---
    ("finance.yahoo.com",         "US"),
    ("yahoo.com",                 "US"),      # any Yahoo host: always re-scrape
    ("nasdaq.com",                "US"),
    ("marketwatch.com",           "US"),
    ("marketbeat.com",            "US"),
    ("thestreet.com",             "US"),
    ("fool.com",                  "US"),
    ("investors.com",             "US"),
    ("investing.com",             "US"),
    ("morningstar.com",           "US"),
    ("finviz.com",                "US"),
    ("barchart.com",              "US"),
    ("stockanalysis.com",         "US"),
    ("seekingalpha.com",          "US"),
    ("tikr.com",                  "US"),
    ("tradingview.com",           "US"),
    ("nyse.com",                  "US"),
]

# 2) General-news sites -> volatile ONLY when path looks market/stock-related.
MARKET_PATH_HOSTS = {
    # Indian general-news sites
    "economictimes.indiatimes.com": ("IN", ["markets", "stock", "sensex", "nifty", "earnings", "investing"]),
    "livemint.com":                ("IN", ["markets", "stock", "sensex", "nifty", "earnings", "investing"]),
    "business-standard.com":       ("IN", ["markets", "stock", "sensex", "nifty", "earnings", "investing"]),
    "timesofindia.indiatimes.com": ("IN", ["markets", "stock", "sensex", "nifty", "earnings", "investing"]),
    # US general-news sites
    "cnbc.com":                    ("US", ["markets", "stock", "stocks", "quote", "earnings", "ipo", "investing"]),
    "wsj.com":                     ("US", ["markets", "stock", "quote", "earnings", "ipo", "investing"]),
    "bloomberg.com":               ("US", ["quote", "markets", "stock", "earnings", "ipo", "investing"]),
    "reuters.com":                 ("US", ["markets", "stock", "earnings", "ipo"]),
    "ft.com":                      ("US", ["markets", "stocks", "earnings", "investing"]),
    "yahoo.com":                   ("US", ["markets", "stock", "quote", "earnings", "ipo", "investing"]),
}

# Extra hosts set via env, e.g. EXTRA_STOCK_HOSTS=zerodha.com,groww.com
EXTRA_STOCK_HOSTS = [
    h.strip().lower().rstrip(".")
    for h in os.environ.get("EXTRA_STOCK_HOSTS", "").split(",")
    if h.strip()
]

# 3) Keyword fallback: any URL containing these substrings (whole URL, lowercase).
VOLATILE_KEYWORDS = [
    k.strip().lower()
    for k in os.environ.get(
        "VOLATILE_URL_KEYWORDS",
        "stock,quote,ticker,finance,market,nasdaq,nyse,shares,earnings,ipo,portfolio,sensex,nifty,nse,bse,rupee",
    ).split(",")
    if k.strip()
]

YAHOO_HOST = re.compile(r"(^|\.)yahoo\.com$", re.IGNORECASE)


def _host_matches(host: str, site: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return host == site or host.endswith("." + site)


def classify_url(url: str) -> dict:
    """Classify a URL as stock/market-volatile or not.

    Returns {"volatile": bool, "market": str, "reason": str}.
    market = "IN" | "US" | "IN+US" | "GLOBAL" | "CUSTOM" | ""
    reason = "stock-site:<host>" | "market-path:<host>" | "extra-stock-site:<host>" | "keyword" | "none"
    """
    raw = (url or "").strip()
    low = raw.lower()
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower().rstrip(".")
    path = (parsed.path or "").lower()

    # 1) Stock-only sites -> volatile
    for site, market in STOCK_HOST_MARKETS:
        if _host_matches(host, site):
            return {"volatile": True, "market": market, "reason": f"stock-site:{site}"}
    for site in EXTRA_STOCK_HOSTS:
        if _host_matches(host, site):
            return {"volatile": True, "market": "CUSTOM", "reason": f"extra-stock-site:{site}"}

    # 2) General-news sites -> volatile only on market/stock paths
    for site, (market, needles) in MARKET_PATH_HOSTS.items():
        if _host_matches(host, site) and any(n in path for n in needles):
            return {"volatile": True, "market": market, "reason": f"market-path:{site}"}

    # 3) Yahoo hosts are ALWAYS volatile (belt-and-braces)
    if YAHOO_HOST.search(host):
        return {"volatile": True, "market": "US", "reason": "yahoo-host"}

    # 4) Keyword fallback
    if any(k in low for k in VOLATILE_KEYWORDS):
        return {"volatile": True, "market": "GLOBAL", "reason": "keyword"}

    return {"volatile": False, "market": "", "reason": "none"}


def is_volatile_url(url: str) -> bool:
    return classify_url(url)["volatile"]


# ---------------- DB pool ----------------
pool: Optional[AsyncConnectionPool] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool
    pool = AsyncConnectionPool(DATABASE_URL, min_size=1, max_size=10, open=False)
    await pool.open()
    logger.info("DB pool opened")
    try:
        yield
    finally:
        await pool.close()
        logger.info("DB pool closed")


app = FastAPI(lifespan=lifespan)


# ---------------- Models ----------------
class LoaderRequest(BaseModel):
    urls: List[str]


# ---------------- Helpers ----------------
def hash_url(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


async def get_cached(url: str) -> Optional[str]:
    """Return cached markdown if present AND last accessed within TTL, else None."""
    url_hash = hash_url(url)
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT data
                FROM crawler_data
                WHERE url_hash = %s
                  AND content_type = %s
                  AND last_accessed >= now() - make_interval(secs => %s)
                """,
                (url_hash, CONTENT_TYPE, CACHE_TTL_SECONDS),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            await cur.execute(
                """
                UPDATE crawler_data SET last_accessed = now()
                WHERE url_hash = %s AND content_type = %s
                """,
                (url_hash, CONTENT_TYPE),
            )
            await conn.commit()
            return row["data"]


async def upsert_cache(url: str, content: str) -> None:
    url_hash = hash_url(url)
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO crawler_data
                    (url, url_hash, content_type, data, crawl_timestamp, last_updated, last_accessed, created_at)
                VALUES (%s, %s, %s, %s, now(), now(), now(), now())
                ON CONFLICT (url_hash) DO UPDATE SET
                    url = EXCLUDED.url,
                    data = EXCLUDED.data,
                    crawl_timestamp = now(),
                    last_updated = now(),
                    last_accessed = now()
                """,
                (url, url_hash, CONTENT_TYPE, content),
            )
            await conn.commit()


async def _scrape(url: str, client: httpx.AsyncClient) -> str:
    """Scrape a URL with crawl4ai. Returns markdown (may be error/empty)."""
    resp = await client.post(CRAWL4AI_URL, json={"url": url, "filter": "fit"})
    resp.raise_for_status()
    data = resp.json()
    content = data.get("markdown", "")
    if len(content) < MIN_CONTENT_LEN:
        logger.info(f"Fallback: {url} returned only {len(content)} chars with filter=fit, retrying raw")
        resp = await client.post(CRAWL4AI_URL, json={"url": url})
        resp.raise_for_status()
        data = resp.json()
        content = data.get("markdown", "")
        logger.info(f"Fallback fetched {url}: {len(content)} chars")
    else:
        logger.info(f"Fetched {url}: {len(content)} chars")
    return content


async def fetch_url(url: str, client: httpx.AsyncClient, sem: asyncio.Semaphore) -> dict:
    cls = classify_url(url)
    volatile = cls["volatile"]
    market = cls["market"]

    try:
        async with sem:
            # Only cache non-volatile URLs
            if not volatile:
                cached = await get_cached(url)
                if cached is not None:
                    logger.info(f"Cache hit for {url} ({market or 'other'}): {len(cached)} chars")
                    return {
                        "page_content": cached,
                        "metadata": {
                            "source": url,
                            "cached": True,
                            "volatile": False,
                            "market": market,
                            "class_reason": cls["reason"],
                        },
                    }

            logger.info(f"Always scraping fresh ({market or 'other'}): {url} [{cls['reason']}]")

            last_err = None
            content = ""
            for attempt in range(1, MAX_RETRIES + 1):
                try:
                    content = await _scrape(url, client)
                    break
                except Exception as e:
                    last_err = e
                    logger.warning(f"Attempt {attempt}/{MAX_RETRIES} failed for {url}: {e}")

            if content and not content.startswith("Error"):
                # Never cache volatile (yahoo/stock) URLs
                if not volatile:
                    await upsert_cache(url, content)
                return {
                    "page_content": content,
                    "metadata": {
                        "source": url,
                        "cached": False,
                        "volatile": volatile,
                        "market": market,
                        "class_reason": cls["reason"],
                    },
                }

            err_msg = str(last_err) if last_err else (last_err or "empty or error content from crawl4ai")
            return {
                "page_content": f"Error fetching {url}: {err_msg}",
                "metadata": {
                    "source": url,
                    "cached": False,
                    "volatile": volatile,
                    "market": market,
                    "class_reason": cls["reason"],
                },
            }
    except Exception as e:
        logger.error(f"Error fetching {url}: {e}")
        return {
            "page_content": f"Error fetching {url}: {e}",
            "metadata": {
                "source": url,
                "cached": False,
                "volatile": volatile,
                "market": market,
                "class_reason": cls["reason"],
            },
        }


# ---------------- Endpoints ----------------
@app.post("/search")
async def search(req: LoaderRequest, authorization: str = Header(None)):
    if PROXY_API_KEY:
        expected = f"Bearer {PROXY_API_KEY}"
        if authorization != expected:
            raise HTTPException(status_code=401, detail="Invalid API key")

    if not req.urls:
        raise HTTPException(status_code=400, detail="No URLs provided")

    logger.info(f"Received {len(req.urls)} URLs to fetch")
    sem = asyncio.Semaphore(MAX_CONCURRENCY)
    async with httpx.AsyncClient(timeout=60) as client:
        tasks = [fetch_url(url, client, sem) for url in req.urls]
        results = await asyncio.gather(*tasks)

    volatile_count = sum(1 for r in results if r["metadata"].get("volatile"))
    market_counts = {}
    for r in results:
        m = r["metadata"].get("market") or "other"
        market_counts[m] = market_counts.get(m, 0) + 1

    success = sum(1 for r in results if not r["page_content"].startswith("Error"))
    logger.info(
        f"Done: {success}/{len(req.urls)} successful | volatile: {volatile_count} | "
        f"market: {market_counts}"
    )
    return list(results)


@app.get("/health")
async def health():
    try:
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT 1")
                await cur.fetchone()
        return {"status": "ok", "db": "ok"}
    except Exception as e:
        logger.error(f"Health check DB error: {e}")
        return {"status": "degraded", "db": "error", "detail": str(e)}
