from __future__ import annotations

"""
Dealer Sales APIs (Static, Cached, Low Latency)

Serves dealer-level sales analytics from processed parquet tables via DuckDB.

Design goals
- Low latency: query compact serving tables (not raw sales fact)
- Low cost: no warehouse dependency, DuckDB reads parquet locally
- Deterministic: default asOfDate = dataset max invoice_date (static mode)

Business filters supported (NEW requirement):
- MTD, QTD, YTD, PREVIOUS MONTH, PREVIOUS QUARTER

Comparison logic (NEW):
- MTD/QTD/YTD: CY vs PY (same window last year)
- PREVIOUS MONTH: last full calendar month vs same month last year (YoY)
- PREVIOUS QUARTER: last full fiscal quarter vs same quarter last year (YoY)

Fiscal year:
- Apr-Mar (Q1=Apr-Jun, Q2=Jul-Sep, Q3=Oct-Dec, Q4=Jan-Mar)

Measures:
- value_sum: configured upstream (today: total value/amount; later can be Sale Amount)
- volume_sum: litres
"""

from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from typing import Any, AsyncIterator, Callable, Dict, List, Literal, Optional, Tuple

import asyncio
import json
import os
import hmac
import time
import math
import html
import re
from urllib.parse import unquote
from fastapi import FastAPI, HTTPException, Query, Header, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import Response

from src.config import CHANNEL_MAP
from src.utils_time import windows_for_filter
from src.db import get_pool, init_pool, close_pool, get_max_invoice_date, T_BASE, T_CAT, T_CH, T_SB
from src.cache import get_or_compute, make_key, close_redis, cache_get, cache_set
from src.analytics import record_request as _record_request, get_stats as _get_stats
from src.analytics_flush import run_flush_loop as _run_flush_loop
from src.cart_recs import cart_recs_router, close_cart_recs

from dotenv import load_dotenv
load_dotenv()

FilterKey = Literal["MTD", "YTD", "QTD", "PREVIOUS MONTH", "PREVIOUS QUARTER"]
PeriodType = Literal["MTD", "YTD", "QTD", "PREVIOUS MONTH", "PREVIOUS QUARTER", "CUSTOM"]
SortBy = Literal["value", "volume", "growth"]  # for product search
SortOrder = Literal["asc", "desc"]

FILTERS: List[FilterKey] = ["MTD", "YTD", "QTD", "PREVIOUS MONTH", "PREVIOUS QUARTER"]

# Redis TTL for valid-filters cache per dealer (5 min)
_VALID_FILTERS_TTL = 300
# OpenAPI-documented category names for products/search (accept even if dealer has no rows for that category).
ALLOWED_CATEGORY_NAMES: List[str] = [
    "Collaterals",
    "Colorants",
    "Company PS",
    "Enamels",
    "Exterior",
    "Inst. Ext. Waterproofing Spl",
    "Institutional Exterior Paints Regular",
    "Institutional Exterior Waterproofing Reg",
    "Institutional Interior Paints Regular",
    "Institutional Metal Regular",
    "Interior",
    "Painting Tools",
    "Unknown",
    "Waterproofing",
    "Wood Paints",
]
SUBBRAND_CANONICAL: List[str] = ["Alldry", "Allwood", "Allwood Pro", "Artist", "Calista", "Collaterals", "One", "Prime", "Sample Kit", "Style"]
# OpenAPI-documented subBrand values + DB fallback label "Others" (COALESCE(subbrand_name,'Others')).
ALLOWED_SUBBRAND_NAMES: List[str] = SUBBRAND_CANONICAL + ["Others"]
ALLOWED_CHANNEL_IDS: List[str] = ["10", "11", "12", "21"]


def _canonicalize_subbrand_filters(tokens: List[str]) -> List[str]:
    """Map user input to documented casing so SQL IN matches parquet values."""
    by_lc = {n.lower(): n for n in ALLOWED_SUBBRAND_NAMES}
    return [by_lc[t.lower()] for t in tokens]


def _canonicalize_category_filters(tokens: List[str]) -> List[str]:
    by_lc = {n.lower(): n for n in ALLOWED_CATEGORY_NAMES}
    return [by_lc[t.lower()] for t in tokens]

# P1 Security: strict dealer_id path segment — blocks traversal, encoded slashes/dots, and multi-pass decoding bypass.
# Allowed: 1-64 chars, [A-Za-z0-9_-] only (no dots, slashes, percent, or null).
_DEALER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_MAX_DEALER_PATH_UNQUOTE_ROUNDS = 8

INVALID_DEALER_ID_BODY = {
    "errorCode": "INVALID_DEALER_ID",
    "message": "dealer_id must be 1-64 characters: letters, digits, underscore, or hyphen only (no encoded slashes or dots).",
}


def _dealer_id_fully_decoded(segment: str) -> str:
    """Apply URL-decoding until stable to close double-encoding (%252F → %2F → /) bypasses."""
    cur = segment or ""
    for _ in range(_MAX_DEALER_PATH_UNQUOTE_ROUNDS):
        nxt = unquote(cur)
        if nxt == cur:
            return nxt
        cur = nxt
    return cur


def validate_dealer_id_path_segment(segment: str) -> bool:
    """
    True only if the segment is a safe opaque dealer identifier after full decoding.
    """
    if not segment:
        return False
    decoded = _dealer_id_fully_decoded(segment)
    if not decoded:
        return False
    return bool(_DEALER_ID_RE.fullmatch(decoded))


def _invalid_dealer_id_response(request: Optional[Request] = None) -> JSONResponse:
    """
    Return 400 for bad dealer path segments. Optionally mirror CORS for the request
    Origin so browser/Swagger UI see a real response (not opaque 'Failed to fetch').
    """
    resp = JSONResponse(status_code=400, content={"detail": INVALID_DEALER_ID_BODY})
    if request is not None:
        origin = (request.headers.get("origin") or "").strip()
        allowed = [o.strip() for o in ALLOWED_ORIGINS if o.strip()]
        if origin and origin in allowed:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Credentials"] = "true"
    return resp


# -----------------------------
# Auth + CORS (Shared Secret)
# -----------------------------
# You (server host) set these in environment / .env:
#   DEALER_API_KEY="some-secret"
#   ALLOWED_ORIGINS="http://localhost:3000,https://api.example.com"
#
# Frontend must send header:
#   x-api-key: <DEALER_API_KEY>


# -----------------------------
# Auth + CORS (Shared Secret) + Swagger "Authorize" support
# -----------------------------
DEALER_API_KEY = os.getenv("DEALER_API_KEY", "").strip()

# Browser private cache for dealer endpoints (mitigates duplicate frontend fetches).
_BROWSER_CACHE_SECONDS = max(0, int(os.getenv("API_BROWSER_CACHE_SECONDS", "0").strip() or "0"))


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    await init_pool()
    flush_task = asyncio.create_task(_run_flush_loop())
    try:
        yield
    finally:
        flush_task.cancel()
        await close_pool()
        await close_redis()
        await close_cart_recs()


app = FastAPI(
    title="Dealer Sales APIs",
    version="3.0.0",
    swagger_ui_parameters={"persistAuthorization": True},
    lifespan=_lifespan,
)

ALLOWED_ORIGINS = os.getenv(
    "ALLOWED_ORIGINS",
    "http://localhost:3000,http://localhost:5173,http://127.0.0.1:3000",
).split(",")


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """VAPT/CWE-693: prevent proxy caching of dealer data, MIME sniffing, baseline CSP on API responses."""

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        if _BROWSER_CACHE_SECONDS > 0 and request.url.path.startswith("/dealers/"):
            response.headers["Cache-Control"] = f"private, max-age={_BROWSER_CACHE_SECONDS}"
        else:
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        # Swagger/Redoc are HTML+JS; default-src 'none' makes /docs return 200 but a blank page in browsers.
        p = request.url.path
        if not (
            p == "/docs"
            or p.startswith("/docs/")
            or p == "/redoc"
            or p.startswith("/redoc/")
        ):
            response.headers["Content-Security-Policy"] = "default-src 'none'"
        return response


_inflight_http: Dict[str, asyncio.Future] = {}
_inflight_http_lock = asyncio.Lock()


class RequestCoalesceMiddleware(BaseHTTPMiddleware):
    """Merge identical in-flight GET /dealers/* requests (duplicate frontend fetches)."""

    async def dispatch(self, request: Request, call_next):
        if request.method != "GET":
            return await call_next(request)
        path = request.url.path
        if not path.startswith("/dealers/"):
            return await call_next(request)

        api_key = (request.headers.get("x-api-key") or "").strip()
        q = request.url.query
        key = f"{api_key}|{path}?{q}" if q else f"{api_key}|{path}"

        async with _inflight_http_lock:
            existing = _inflight_http.get(key)
            if existing is not None:
                fut = existing
                leader = False
            else:
                fut = asyncio.get_running_loop().create_future()
                _inflight_http[key] = fut
                leader = True

        if not leader:
            return await fut

        try:
            response = await call_next(request)
            body = b""
            async for chunk in response.body_iterator:
                body += chunk
            headers = dict(response.headers)
            shared = Response(
                content=body,
                status_code=response.status_code,
                headers=headers,
                media_type=response.media_type,
            )
            if not fut.done():
                fut.set_result(shared)
            return Response(
                content=body,
                status_code=response.status_code,
                headers=headers,
                media_type=response.media_type,
            )
        except Exception as exc:
            if not fut.done():
                fut.set_exception(exc)
            raise
        finally:
            async with _inflight_http_lock:
                if _inflight_http.get(key) is fut:
                    _inflight_http.pop(key, None)


_REQUEST_TIMEOUT = max(5, int(os.getenv("REQUEST_TIMEOUT_SECONDS", "30")))


class TimeoutMiddleware(BaseHTTPMiddleware):
    """Return 503 if a /dealers/* request exceeds REQUEST_TIMEOUT_SECONDS.

    Prevents slow queries from accumulating and exhausting the thread pool
    under peak load. Non-dealer paths (health, docs) are excluded.
    """
    async def dispatch(self, request: Request, call_next):
        if not request.url.path.startswith("/dealers/"):
            return await call_next(request)
        try:
            return await asyncio.wait_for(call_next(request), timeout=_REQUEST_TIMEOUT)
        except asyncio.TimeoutError:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "request_timeout",
                    "detail": f"Request exceeded {_REQUEST_TIMEOUT}s limit. Try again or contact support.",
                },
            )


# asyncio keeps only a weak reference to a running task, so a bare
# ensure_future() can be garbage-collected before it finishes. Hold a strong
# reference until each task completes.
_analytics_tasks: "set[asyncio.Task]" = set()


class AnalyticsMiddleware(BaseHTTPMiddleware):
    """Fire-and-forget per-request metrics to Redis. Failures are silent."""
    async def dispatch(self, request: Request, call_next):
        if request.method == "OPTIONS":
            return await call_next(request)
        start = time.monotonic()
        response = await call_next(request)
        duration_ms = int((time.monotonic() - start) * 1000)
        task = asyncio.ensure_future(
            _record_request(
                request.url.path,
                duration_ms,
                response.status_code,
                dict(request.query_params),
            )
        )
        _analytics_tasks.add(task)
        task.add_done_callback(_analytics_tasks.discard)
        return response


# Middleware stack — add_middleware is applied in reverse (last call = outermost).
# Execution order: CORS → Coalesce → Timeout → Security → Gzip → Analytics → handler
app.add_middleware(AnalyticsMiddleware)               # innermost — measures true handler latency
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(TimeoutMiddleware)                 # cancel slow requests before they pile up
app.add_middleware(RequestCoalesceMiddleware)
# CORS must be outermost so even 400/503 early returns still get CORS headers in browsers.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in ALLOWED_ORIGINS if o.strip()],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    # P1: strict dealer_id validation before routing (path traversal / encoding bypass).
    if request.url.path.startswith("/dealers/"):
        raw_path = request.scope.get("raw_path", b"").decode("latin-1", errors="ignore").lower()
        path_lc = request.url.path.lower()
        # Fast reject: encoded separators / null / encoded dots (..). Scan both raw_path and
        # decoded path — some ASGI servers leave raw_path empty or normalize differently;
        # reverse proxies may only forward scope["path"].
        raw_bad = (
            "%2f",
            "%5c",
            "%00",
            "%252f",
            "%255c",
            "%2500",
            "%2e%2e",
            "..%2f",
            "..%5c",
        )
        if any(token in raw_path for token in raw_bad) or any(token in path_lc for token in raw_bad):
            return _invalid_dealer_id_response(request)
        parts = request.url.path.split("/", 3)
        dealer_seg = parts[2] if len(parts) > 2 else ""
        # Real dealer_id tokens are [A-Za-z0-9_-] only — never '%'. Stops all %-encoding chains.
        if "%" in dealer_seg:
            return _invalid_dealer_id_response(request)
        if not validate_dealer_id_path_segment(dealer_seg):
            return _invalid_dealer_id_response(request)

    # Public endpoints (no key required)
    if request.url.path in ("/health", "/docs", "/openapi.json", "/redoc"):
        return await call_next(request)

    # Allow CORS preflight without auth
    if request.method == "OPTIONS":
        return await call_next(request)

    # DEV convenience: if key not set, don't enforce
    if DEALER_API_KEY == "":
        return await call_next(request)

    provided = (request.headers.get("x-api-key") or "").strip()
    if not hmac.compare_digest(provided, DEALER_API_KEY):
        return JSONResponse(status_code=401, content={"detail": "Unauthorized"})

    return await call_next(request)

# --- Swagger OpenAPI security scheme so "Authorize" works in /docs ---
def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema

    from fastapi.openapi.utils import get_openapi

    openapi_schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )

    openapi_schema.setdefault("components", {}).setdefault("securitySchemes", {})
    openapi_schema["components"]["securitySchemes"]["ApiKeyAuth"] = {
        "type": "apiKey",
        "in": "header",
        "name": "x-api-key",
    }

    # Apply security globally (Swagger will send x-api-key once authorized)
    openapi_schema["security"] = [{"ApiKeyAuth": []}]
    # /health is intentionally public for probes and uptime checks.
    if "/health" in openapi_schema.get("paths", {}) and "get" in openapi_schema["paths"]["/health"]:
        openapi_schema["paths"]["/health"]["get"]["security"] = []
        desc = openapi_schema["paths"]["/health"]["get"].get("description", "")
        suffix = "Public endpoint intentionally left unauthenticated for health probes."
        openapi_schema["paths"]["/health"]["get"]["description"] = (desc + "\n\n" + suffix).strip()

    app.openapi_schema = openapi_schema
    return app.openapi_schema

app.openapi = custom_openapi

# Postgres table names (replaces DuckDB parquet view aliases)
VIEW_BASE = T_BASE  # "dealer_day_baseproduct"
VIEW_CAT  = T_CAT   # "dealer_day_category"
VIEW_CH   = T_CH    # "dealer_day_channel"
VIEW_SB   = T_SB    # "dealer_day_subbrand"


def _metric_sum_cols() -> Tuple[str, str]:
    return "value_sum", "volume_sum"


async def _dataset_max_invoice_date() -> date:
    return await get_max_invoice_date()


async def _parse_as_of(as_of: Optional[str]) -> date:
    """
    Parse asOfDate (YYYY-MM-DD). Defaults to dataset max invoice_date.
    Clamps future asOfDate to dataset max.
    """
    max_d = await _dataset_max_invoice_date()

    if not as_of:
        return max_d

    try:
        d = datetime.strptime(as_of, "%Y-%m-%d").date()
    except ValueError as e:
        raise HTTPException(status_code=422, detail="asOfDate must be YYYY-MM-DD") from e

    return d if d <= max_d else max_d

def _r2(x: Any) -> float:
    try:
        return round(float(x or 0.0), 2)
    except Exception:
        return 0.0
    
def _growth_pct(cur: float, prev: float) -> float:
    """
    growth% = (cur - prev) / abs(prev) * 100

    Uses ``abs(prev)`` so crossing from negative to positive (or vice versa)
    reflects the direction of change correctly, e.g. prev=-11170, cur=47073 -> +521%.

    Rules:
      - if prev == 0 and cur == 0 -> 0
      - if prev == 0 and cur != 0 -> 100
      - else signed delta over |prev|
    Always returns a number (no nulls). Rounded to 2 decimals.
    """
    cur = float(cur or 0.0)
    prev = float(prev or 0.0)

    if prev == 0:
        return 0.0 if cur == 0 else 100.0

    return _r2(((cur - prev) / abs(prev)) * 100.0)


def _growth_pct_sql(cur_expr: str, prev_expr: str) -> str:
    """DuckDB CASE expression matching :func:`_growth_pct`."""
    return f"""
    CASE
      WHEN COALESCE({prev_expr}, 0) = 0 THEN
        CASE WHEN COALESCE({cur_expr}, 0) = 0 THEN 0 ELSE 100 END
      ELSE ((COALESCE({cur_expr}, 0) - {prev_expr}) / ABS({prev_expr})) * 100
    END
    """.strip()


def _quarter_label_from_date_sql(date_col: str = "invoice_date") -> str:
    return f"""
      CASE
        WHEN EXTRACT(month FROM {date_col}) IN (4,5,6) THEN 'Q1'
        WHEN EXTRACT(month FROM {date_col}) IN (7,8,9) THEN 'Q2'
        WHEN EXTRACT(month FROM {date_col}) IN (10,11,12) THEN 'Q3'
        ELSE 'Q4'
      END
    """

def _nice_top(max_val: float) -> float:
    """
    Round UP max_val to a human-friendly Indian scale:

    Value axis:
      < 1,000        → nearest 100
      < 1,00,000     → nearest 1,000
      < 1,00,00,000  → nearest 1,00,000 (Lakh)
      >= 1,00,00,000 → nearest 1,00,00,000 (Crore)
    """
    max_val = float(max_val or 0.0)
    if max_val <= 0:
        return 0.0

    if max_val < 1_000:
        step = 100
    elif max_val < 1_00_000:
        step = 1_000
    elif max_val < 1_00_00_000:
        step = 1_00_000
    else:
        step = 1_00_00_000

    return math.ceil(max_val / step) * step


def _axis_ticks_equal(max_val: float) -> List[float]:
    """
    5 ticks: 0, 25%, 50%, 75%, 100% of a rounded 'top'.
    Always equally spaced.
    """
    top = _nice_top(max_val)
    if top <= 0:
        return [0.0, 0.0, 0.0, 0.0, 0.0]
    step = top / 4.0
    return [0.0, step, 2*step, 3*step, top]

def _fmt_value_indian(n: float) -> str:
    """
    Value axis label rules:
    - abs(n) <= 99,999           -> show as full number (no suffix)
    - 1,00,000 .. 99,99,999      -> Lakhs (L)
    - >= 1,00,00,000             -> Crores (Cr)
    """
    n = float(n or 0.0)
    if n == 0:
        return "0"

    absn = abs(n)

    if absn <= 99_999:
        return str(int(round(n)))

    if absn >= 1_00_00_000:  # 1 Cr
        v = n / 1_00_00_000
        s = f"{v:.1f}Cr"
        return s.replace(".0Cr", "Cr")

    # Lakhs
    v = n / 1_00_000
    s = f"{v:.1f}L"
    return s.replace(".0L", "L")


def _fmt_volume_ltrs_or_kltrs(n: float) -> str:
    """
    Volume axis label rules:
    - abs(n) <= 999     -> '<n> Ltrs'
    - >= 1000           -> 'x.y KLtrs'
    """
    n = float(n or 0.0)
    if n == 0:
        return "0"

    absn = abs(n)

    if absn <= 999:
        return f"{int(round(n))} Ltrs"

    v = n / 1000.0
    s = f"{v:.1f} KLtrs"
    return s.replace(".0 KLtrs", " KLtrs")


def _axis_ranges_equal_fmt(max_val: float, kind: str) -> List[str]:
    """
    kind:
      - 'value'  -> <=99,999 raw else L/Cr
      - 'volume' -> <=999 Ltrs else KLtrs
    """
    ticks = _axis_ticks_equal(max_val)
    if kind == "value":
        return [_fmt_value_indian(t) for t in ticks]
    return [_fmt_volume_ltrs_or_kltrs(t) for t in ticks]


def _safe_channel_name(channel_id: Any) -> str:
    if channel_id is None:
        return "Unknown"
    try:
        cid = int(str(channel_id).strip())
    except Exception:
        return "Others"
    return CHANNEL_MAP.get(cid, "Others")

def _parse_csv(raw: Optional[str]) -> List[str]:
    """Comma-separated string -> list; 'All' => []"""
    if raw is None:
        return []
    parts = [x.strip() for x in str(raw).split(",") if x.strip()]
    if any(p.lower() == "all" for p in parts):
        return []
    # de-dupe preserve order
    seen = set()
    out = []
    for x in parts:
        k = x.lower()
        if k not in seen:
            out.append(x)
            seen.add(k)
    return out

def _sql_in_list(values: List[str]) -> str:
    return ",".join("'" + str(v).replace("'", "''") + "'" for v in values)

def _validate_channels(ch_list: List[str]) -> None:
    """Raise 422 if any channel id is not in ALLOWED_CHANNEL_IDS."""
    bad = [c for c in ch_list if c not in ALLOWED_CHANNEL_IDS]
    if bad:
        raise HTTPException(
            status_code=422,
            detail={
                "errorCode": "INVALID_FILTER_VALUE",
                "message": f"Invalid distributionChannel value(s): {', '.join(bad)}",
                "hint": f"Allowed values: {', '.join(ALLOWED_CHANNEL_IDS)} (or 'All')",
            },
        )

def _sanitize_for_message(raw: Any) -> str:
    return html.escape(str(raw), quote=True)

async def _assert_dealer_exists(dealer_id: str) -> None:
    if not validate_dealer_id_path_segment(dealer_id):
        raise HTTPException(status_code=400, detail=INVALID_DEALER_ID_BODY)
    cache_key = f"dealer_exists:{dealer_id}"
    cached = await cache_get(cache_key)
    if cached is not None:
        if cached == "1":
            return
        raise HTTPException(
            status_code=404,
            detail={
                "errorCode": "DEALER_NOT_FOUND",
                "message": f"Dealer '{dealer_id}' not found in processed dataset",
            },
        )
    q = f"SELECT 1 FROM {VIEW_BASE} WHERE dealer_id = $1 LIMIT 1"
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(q, dealer_id)

    if row is None:
        await cache_set(cache_key, "0", _VALID_FILTERS_TTL)
        raise HTTPException(
            status_code=404,
            detail={
                "errorCode": "DEALER_NOT_FOUND",
                "message": f"Dealer '{dealer_id}' not found in processed dataset",
            },
        )
    await cache_set(cache_key, "1", _VALID_FILTERS_TTL)

def _ordinal(n: int) -> str:
    if 10 <= (n % 100) <= 20:
        suf = "th"
    else:
        suf = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf}"


def _mtd_bucket_labels(end_day: int) -> Dict[str, str]:
    """
    Returns a map of canonical bucket -> display label.
    The bucket that contains end_day is truncated to end_day (e.g., 15th-19th).
    """
    end_day = int(end_day or 0)

    def _cap(a: int, b: int) -> int:
        return min(end_day, b)

    b1 = f"1st-{_ordinal(_cap(1, 7))}" if end_day <= 7 else "1st-7th"
    b2 = f"8th-{_ordinal(_cap(8, 14))}" if 8 <= end_day <= 14 else "8th-14th"
    b3 = f"15th-{_ordinal(_cap(15, 21))}" if 15 <= end_day <= 21 else "15th-21st"
    b4 = f"22nd-{_ordinal(_cap(22, 28))}" if 22 <= end_day <= 28 else "22nd-28th"
    b5 = f"29th-{_ordinal(end_day)}" if end_day >= 29 else "29th-31st"

    return {
        "1st-7th": b1,
        "8th-14th": b2,
        "15th-21st": b3,
        "22nd-28th": b4,
        "29th-31st": b5,
    }

# -----------------------------
# Health
# -----------------------------

@app.get("/health", tags=["health"])
async def health():
    "Check if the API is running. Accessible without authentication."
    return {"status": "ok", "maxInvoiceDate": str(await _dataset_max_invoice_date())}


@app.get("/internal/stats", tags=["internal"])
async def internal_stats():
    """
    Request analytics — call counts, avg/slow response times, cache hit rate,
    filter usage (distributionChannel, period), top dealers for today.
    Requires x-api-key. Data stored in Redis; returns empty structure if Redis is unavailable.
    """
    return await _get_stats()


# -----------------------------
# 1) Overall Sales Summary
# -----------------------------
def _overall_summary_valid_buckets(filter_key: str, w) -> List[str]:
    """
    Buckets for x-axis.

    Rules:
    - MTD: weekly buckets but the LAST bucket truncates to asOfDate (e.g., 15th-19th)
    - PREVIOUS MONTH: fixed weekly buckets (full month)
    - YTD: ALWAYS show Q1-Q4 (FY Apr-Mar) for stable UI, fill missing with 0
    - QTD / PREVIOUS QUARTER: months between window start and end (as currently)
    """
    if filter_key == "MTD":
        end_day = w.cur_end.day
        labels = _mtd_bucket_labels(end_day)
        buckets = []
        if end_day >= 1:
            buckets.append(labels["1st-7th"])
        if end_day >= 8:
            buckets.append(labels["8th-14th"])
        if end_day >= 15:
            buckets.append(labels["15th-21st"])
        if end_day >= 22:
            buckets.append(labels["22nd-28th"])
        if end_day >= 29:
            buckets.append(labels["29th-31st"])
        return buckets

    if filter_key == "PREVIOUS MONTH":
        # Full previous month = all fixed buckets
        return ["1st-7th", "8th-14th", "15th-21st", "22nd-28th", "29th-31st"]

    if filter_key == "YTD":
        # FY Apr-Mar => Always show all quarters for stable chart
        return ["Q1", "Q2", "Q3", "Q4"]

    if filter_key in ("QTD", "PREVIOUS QUARTER"):
        out = []
        cur = w.cur_start
        while cur <= w.cur_end:
            lbl = cur.strftime("%b")
            if lbl not in out:
                out.append(lbl)
            cur = (cur.replace(day=1) + timedelta(days=32)).replace(day=1)
        return out

    return []


def _overall_summary_x_bucket_sql(
    filter_key: str,
    date_col: str = "invoice_date",
    *,
    mtd_end_day: Optional[int] = None,
) -> str:
    # MTD bucket labels are dynamic to end at asOfDate
    if filter_key == "MTD":
        end_day = int(mtd_end_day or 0)
        labels = _mtd_bucket_labels(end_day) if end_day > 0 else {
            "1st-7th": "1st-7th",
            "8th-14th": "8th-14th",
            "15th-21st": "15th-21st",
            "22nd-28th": "22nd-28th",
            "29th-31st": "29th-31st",
        }
        return f"""
        CASE
          WHEN EXTRACT(day FROM {date_col}) BETWEEN 1 AND 7 THEN '{labels["1st-7th"]}'
          WHEN EXTRACT(day FROM {date_col}) BETWEEN 8 AND 14 THEN '{labels["8th-14th"]}'
          WHEN EXTRACT(day FROM {date_col}) BETWEEN 15 AND 21 THEN '{labels["15th-21st"]}'
          WHEN EXTRACT(day FROM {date_col}) BETWEEN 22 AND 28 THEN '{labels["22nd-28th"]}'
          ELSE '{labels["29th-31st"]}'
        END
        """

    # PREVIOUS MONTH stays fixed labels
    if filter_key == "PREVIOUS MONTH":
        return f"""
        CASE
          WHEN EXTRACT(day FROM {date_col}) BETWEEN 1 AND 7 THEN '1st-7th'
          WHEN EXTRACT(day FROM {date_col}) BETWEEN 8 AND 14 THEN '8th-14th'
          WHEN EXTRACT(day FROM {date_col}) BETWEEN 15 AND 21 THEN '15th-21st'
          WHEN EXTRACT(day FROM {date_col}) BETWEEN 22 AND 28 THEN '22nd-28th'
          ELSE '29th-31st'
        END
        """

    if filter_key == "YTD":
        return _quarter_label_from_date_sql(date_col)  # Q1-Q4

    if filter_key in ("QTD", "PREVIOUS QUARTER"):
        return f"TO_CHAR({date_col}, 'Mon')"  # Jan / Feb / Mar

    raise ValueError(f"Unsupported filter {filter_key}")

def _norm_subbrand_name(x: Any) -> str:
    s = "" if x is None else str(x)
    s = s.strip()
    return "Others" if (s == "" or s.lower() == "none" or s.lower() == "null") else s


async def _build_overall_summary_body(
    dealer_id: str,
    as_of_d: date,
    ch_list: List[str],
    distributionChannel: str,
) -> Dict[str, Any]:
    value_col, volume_col = _metric_sum_cols()
    data_rows: List[Dict[str, Any]] = []
    xaxis_ranges: Dict[str, List[str]] = {}

    # One parquet scan total: pull daily totals once, then bucketize per filter in Python.
    wins = {fk: windows_for_filter(fk, as_of_d) for fk in FILTERS}
    gmin = min(w.cur_start for w in wins.values())
    gmax = max(w.cur_end for w in wins.values())

    ch_filter_sql = f"AND CAST(channel_id AS VARCHAR) IN ({_sql_in_list(ch_list)})" if ch_list else ""
    q_daily = f"""
    SELECT
      invoice_date::DATE AS invoice_date,
      SUM(COALESCE({value_col},0))  AS value,
      SUM(COALESCE({volume_col},0)) AS volume
    FROM {VIEW_CH}
    WHERE dealer_id = $1
      AND invoice_date BETWEEN $2 AND $3
      {ch_filter_sql}
    GROUP BY 1
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        daily_rows = await conn.fetch(q_daily, dealer_id, gmin, gmax)

    daily_map = {d: {"value": float(v or 0), "volume": float(vol or 0)} for d, v, vol in daily_rows}

    def _bucket_for(fk: str, d: date, *, mtd_end_day: int) -> str:
        if fk in ("MTD", "PREVIOUS MONTH"):
            day = d.day
            # MTD uses dynamic label truncation; PREVIOUS MONTH fixed.
            if fk == "MTD":
                labels = _mtd_bucket_labels(mtd_end_day)
                if 1 <= day <= 7:
                    return labels["1st-7th"]
                if 8 <= day <= 14:
                    return labels["8th-14th"]
                if 15 <= day <= 21:
                    return labels["15th-21st"]
                if 22 <= day <= 28:
                    return labels["22nd-28th"]
                return labels["29th-31st"]
            # PREVIOUS MONTH fixed buckets
            if 1 <= day <= 7:
                return "1st-7th"
            if 8 <= day <= 14:
                return "8th-14th"
            if 15 <= day <= 21:
                return "15th-21st"
            if 22 <= day <= 28:
                return "22nd-28th"
            return "29th-31st"

        if fk == "YTD":
            # FY Apr-Mar quarter labels
            m = d.month
            if m in (4, 5, 6):
                return "Q1"
            if m in (7, 8, 9):
                return "Q2"
            if m in (10, 11, 12):
                return "Q3"
            return "Q4"

        # QTD and PREVIOUS QUARTER: month short name
        return d.strftime("%b")

    for fk in FILTERS:
        w = wins[fk]
        valid_buckets = _overall_summary_valid_buckets(fk, w)
        xaxis_ranges[fk] = valid_buckets

        # Aggregate daily -> bucket
        bucket_totals: Dict[str, Dict[str, float]] = {b: {"value": 0.0, "volume": 0.0} for b in valid_buckets}
        cur = w.cur_start
        while cur <= w.cur_end:
            day_vals = daily_map.get(cur)
            if day_vals:
                b = _bucket_for(fk, cur, mtd_end_day=w.cur_end.day)
                if b in bucket_totals:
                    bucket_totals[b]["value"] += float(day_vals["value"] or 0.0)
                    bucket_totals[b]["volume"] += float(day_vals["volume"] or 0.0)
            cur += timedelta(days=1)

        for b in valid_buckets:
            vals = bucket_totals.get(b, {"value": 0.0, "volume": 0.0})
            data_rows.append({"xAxis": b, "value": vals["value"], "volume": vals["volume"], "filter": fk})

    axis_by_filter: Dict[str, Dict[str, List[str]]] = {}
    for fk in FILTERS:
        fk_rows = [r for r in data_rows if r["filter"] == fk]
        max_value = max((r["value"] for r in fk_rows), default=0.0)
        max_volume = max((r["volume"] for r in fk_rows), default=0.0)

        axis_by_filter[fk] = {
            "valueRange": _axis_ranges_equal_fmt(max_value, "value"),
            "volumeRange": _axis_ranges_equal_fmt(max_volume, "volume"),
        }

    for r in data_rows:
        r["value"] = _r2(r["value"])
        r["volume"] = _r2(r["volume"])

    return {
        "chartConfig": {
            "title": "Overall Sales Summary",
            "filters": {"timePeriod": FILTERS, "distributionChannel": ["All"] + ch_list if ch_list else ["All"]},
            "xAxis": {
                "label": "Period",
                "MTD": xaxis_ranges["MTD"],
                "YTD": xaxis_ranges["YTD"],
                "QTD": xaxis_ranges["QTD"],
                "PREVIOUS MONTH": xaxis_ranges["PREVIOUS MONTH"],
                "PREVIOUS QUARTER": xaxis_ranges["PREVIOUS QUARTER"],
            },
            "yAxis": {"label": "Value", "byFilter": axis_by_filter},
            "fy": "Apr-Mar",
        },
        "data": data_rows,
        "meta": {"dealerId": dealer_id, "asOfDate": str(as_of_d), "distributionChannel": distributionChannel},
    }


@app.get("/dealers/{dealer_id}/sales/overall-summary", tags=["graphs"])
async def overall_sales_summary(
    dealer_id: str,
    asOfDate: Optional[str] = Query(None, description="YYYY-MM-DD; defaults to dataset max invoice_date"),
    distributionChannel: str = Query("All", description="Comma-separated channel ids (e.g., 11,12) or All"),
):
    """
    Overall Sales Summary

    - MTD: weekly buckets with last bucket truncated to asOfDate (e.g., 15th-19th)
    - PREVIOUS MONTH: fixed weekly buckets (full month)
    - YTD: Q1-Q4 always (FY Apr-Mar), missing quarters filled with 0
    - QTD / PREVIOUS QUARTER: months in window
    """
    await _assert_dealer_exists(dealer_id)
    as_of_d = await _parse_as_of(asOfDate)
    ch_list = _parse_csv(distributionChannel)
    _validate_channels(ch_list)
    cache_key = await make_key("overall-summary", dealer_id, as_of_d, ",".join(ch_list) if ch_list else "All")
    return await get_or_compute(
        cache_key,
        lambda: _build_overall_summary_body(dealer_id, as_of_d, ch_list, distributionChannel),
    )

# -----------------------------
# 2) Top Performing Products
# -----------------------------
@app.get("/dealers/{dealer_id}/sales/top-products", tags=["graphs"])
async def top_products(
    dealer_id: str,
    asOfDate: Optional[str] = Query(None, description="YYYY-MM-DD; defaults to dataset max invoice_date"),
    limit: int = Query(5, ge=1, le=50),
    distributionChannel: str = Query("All", description="Comma-separated channel ids (e.g., 11,12) or All"),
):
    await _assert_dealer_exists(dealer_id)
    as_of_d = await _parse_as_of(asOfDate)
    ch_list = _parse_csv(distributionChannel)
    _validate_channels(ch_list)
    cache_key = await make_key("top-products", dealer_id, as_of_d, limit, ",".join(ch_list) if ch_list else "All")

    async def _build() -> Dict[str, Any]:
        value_col, volume_col = _metric_sum_cols()
        ch_filter_sql = f"AND CAST(channel_id AS VARCHAR) IN ({_sql_in_list(ch_list)})" if ch_list else ""

        # One parquet scan for all filters (was 5 × 3 queries — thrashed IO/CPU under concurrent load).
        wins = [windows_for_filter(fk, as_of_d) for fk in FILTERS]
        gmin = min(min(w.cur_start, w.prev_start) for w in wins)
        gmax = max(max(w.cur_end, w.prev_end) for w in wins)

        def _dsql(d: date) -> str:
            return d.isoformat()

        sum_parts: List[str] = []
        for i, w in enumerate(wins):
            sum_parts.append(
                f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
                f"THEN COALESCE({value_col},0) ELSE 0 END) AS c{i}v"
            )
            sum_parts.append(
                f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.prev_start)}' AND DATE '{_dsql(w.prev_end)}' "
                f"THEN COALESCE({value_col},0) ELSE 0 END) AS p{i}v"
            )
            sum_parts.append(
                f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
                f"THEN COALESCE({volume_col},0) ELSE 0 END) AS c{i}vol"
            )
            sum_parts.append(
                f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.prev_start)}' AND DATE '{_dsql(w.prev_end)}' "
                f"THEN COALESCE({volume_col},0) ELSE 0 END) AS p{i}vol"
            )

        n_f = len(FILTERS)
        having_any = " OR ".join(
            f"(c{i}v <> 0 OR p{i}v <> 0 OR c{i}vol <> 0 OR p{i}vol <> 0)" for i in range(n_f)
        )

        q_all = f"""
        WITH _ranked AS (
          SELECT
            COALESCE(CAST(baseproduct_id AS VARCHAR), 'UNKNOWN') AS productCode,
            MAX(COALESCE(baseproduct_name, 'Unknown')) AS productName,
            {", ".join(sum_parts)}
          FROM {VIEW_BASE}
          WHERE dealer_id = $1
            AND invoice_date BETWEEN DATE '{_dsql(gmin)}' AND DATE '{_dsql(gmax)}'
            {ch_filter_sql}
          GROUP BY 1
        )
        SELECT * FROM _ranked
        WHERE {having_any}
        """

        pool = await get_pool()
        async with pool.acquire() as conn:
            all_rows = await conn.fetch(q_all, dealer_id)

        data: Dict[str, List[Dict[str, Any]]] = {}
        categories_by_filter: Dict[str, List[str]] = {}

        for fi, fk in enumerate(FILTERS):
            base = 2 + 4 * fi
            ranked: List[Tuple[str, str, float, float, float, float]] = []
            for row in all_rows:
                code = str(row[0])
                name = str(row[1])
                cv = float(row[base] or 0)
                pv = float(row[base + 1] or 0)
                cvol = float(row[base + 2] or 0)
                pvol = float(row[base + 3] or 0)
                ranked.append((code, name, cv, pv, cvol, pvol))
            ranked.sort(key=lambda t: t[2], reverse=True)
            top_slice = ranked[:limit]

            top_ids = [t[0] for t in top_slice]
            id_to_name = {t[0]: t[1] for t in top_slice}

            out_rows: List[Dict[str, Any]] = []
            for code, name, cur_v, prev_v, cur_vol, prev_vol in top_slice:
                out_rows.append(
                    {
                        "productCode": code,
                        "productName": name,
                        "volumethisMonth": _r2(cur_vol),
                        "valuethisMonth": _r2(cur_v),
                        "volumelastMonth": _r2(prev_vol),
                        "valuelastMonth": _r2(prev_v),
                        "growthPerc": _growth_pct(cur_v, prev_v),
                    }
                )
            data[fk] = out_rows
            categories_by_filter[fk] = [id_to_name.get(pid, "Unknown") for pid in top_ids]

        axis_by_filter: Dict[str, Dict[str, List[str]]] = {}
        for fk in FILTERS:
            fk_rows = data.get(fk, [])

            fk_max_value = 0.0
            fk_max_volume = 0.0

            for r in fk_rows:
                fk_max_value = max(
                    fk_max_value,
                    float(r.get("valuethisMonth", 0.0) or 0.0),
                    float(r.get("valuelastMonth", 0.0) or 0.0),
                )
                fk_max_volume = max(
                    fk_max_volume,
                    float(r.get("volumethisMonth", 0.0) or 0.0),
                    float(r.get("volumelastMonth", 0.0) or 0.0),
                )

            axis_by_filter[fk] = {
                "valueRange": _axis_ranges_equal_fmt(fk_max_value, "value"),
                "volumeRange": _axis_ranges_equal_fmt(fk_max_volume, "volume"),
            }

        return {
            "chartConfig": {
                "title": "Product Performance",
                "options": ["Value", "Volume"],
                "filters": FILTERS,
                "xAxis": {"label": "Products", "categoriesByFilter": categories_by_filter},
                "yAxis": {"label": "Value/Volume", "byFilter": axis_by_filter},
                "fy": "Apr-Mar",
            },
            "data": data,
            "meta": {"dealerId": dealer_id, "asOfDate": str(as_of_d), "limit": limit, "distributionChannel": distributionChannel},
        }

    return await get_or_compute(cache_key, _build)

# -----------------------------
# 3) Category wise Breakdown
# -----------------------------
@app.get("/dealers/{dealer_id}/sales/category-breakdown", tags=["graphs"])
async def category_breakdown(
    dealer_id: str,
    asOfDate: Optional[str] = Query(None),
    distributionChannel: str = Query("All", description="Comma-separated channel ids (e.g., 11,12) or All"),
):
    await _assert_dealer_exists(dealer_id)
    as_of_d = await _parse_as_of(asOfDate)
    ch_list = _parse_csv(distributionChannel)
    _validate_channels(ch_list)
    cache_key = await make_key("category-breakdown", dealer_id, as_of_d, ",".join(ch_list) if ch_list else "All")

    async def _build() -> Dict[str, Any]:
        value_col, volume_col = _metric_sum_cols()
        ch_filter_sql = f"AND CAST(channel_id AS VARCHAR) IN ({_sql_in_list(ch_list)})" if ch_list else ""

        # One parquet scan for all filters; build category + subcategory splits in Python.
        wins = [windows_for_filter(fk, as_of_d) for fk in FILTERS]
        gmin = min(w.cur_start for w in wins)
        gmax = max(w.cur_end for w in wins)

        def _dsql(d: date) -> str:
            return d.isoformat()

        sum_parts: List[str] = []
        for i, w in enumerate(wins):
            sum_parts.append(
                f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
                f"THEN COALESCE({value_col},0) ELSE 0 END) AS c{i}v"
            )
            sum_parts.append(
                f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
                f"THEN COALESCE({volume_col},0) ELSE 0 END) AS c{i}vol"
            )

        n_f = len(FILTERS)
        having_any = " OR ".join(f"(c{i}v <> 0 OR c{i}vol <> 0)" for i in range(n_f))

        q_all = f"""
        WITH _ranked AS (
          SELECT
            COALESCE(category_name, 'Unknown')     AS category,
            COALESCE(subcategory_name, 'Unknown') AS sub_category,
            {", ".join(sum_parts)}
          FROM {VIEW_CAT}
          WHERE dealer_id = $1
            AND invoice_date BETWEEN DATE '{_dsql(gmin)}' AND DATE '{_dsql(gmax)}'
            {ch_filter_sql}
          GROUP BY 1,2
        )
        SELECT * FROM _ranked
        WHERE {having_any}
        """

        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(q_all, dealer_id)

        # Accumulate per filter: category totals + subcategory totals
        # Structure:
        #   cat_val[fk][cat] -> value
        #   cat_vol[fk][cat] -> volume
        #   sub_val[fk][cat] -> list[(subcat, value)]
        #   sub_vol[fk][cat] -> list[(subcat, volume)]
        cat_val: Dict[str, Dict[str, float]] = {fk: {} for fk in FILTERS}
        cat_vol: Dict[str, Dict[str, float]] = {fk: {} for fk in FILTERS}
        sub_val: Dict[str, Dict[str, Dict[str, float]]] = {fk: {} for fk in FILTERS}
        sub_vol: Dict[str, Dict[str, Dict[str, float]]] = {fk: {} for fk in FILTERS}

        for r in rows:
            cat = str(r[0])
            sub = str(r[1])
            for fi, fk in enumerate(FILTERS):
                base = 2 + 2 * fi
                v = float(r[base] or 0)
                vol = float(r[base + 1] or 0)
                if v:
                    cat_val[fk][cat] = cat_val[fk].get(cat, 0.0) + v
                    sub_val[fk].setdefault(cat, {})
                    sub_val[fk][cat][sub] = sub_val[fk][cat].get(sub, 0.0) + v
                if vol:
                    cat_vol[fk][cat] = cat_vol[fk].get(cat, 0.0) + vol
                    sub_vol[fk].setdefault(cat, {})
                    sub_vol[fk][cat][sub] = sub_vol[fk][cat].get(sub, 0.0) + vol

        data: List[Dict[str, Any]] = []
        for fk in FILTERS:
            # Sort categories by value (consistent with previous behavior)
            cats_sorted = sorted(cat_val[fk].items(), key=lambda kv: kv[1], reverse=True)
            total_value = float(sum(v for _, v in cats_sorted))
            total_volume = float(sum(cat_vol[fk].values()))

            # Build subcategory splits
            sub_map_value: Dict[str, List[Dict[str, Any]]] = {}
            for cat, cat_total_v in cat_val[fk].items():
                items = list((sub_val[fk].get(cat) or {}).items())
                items.sort(key=lambda kv: kv[1], reverse=True)
                sub_map_value[cat] = [
                    {
                        "subCategory": sc,
                        "value": _r2(v),
                        "percentageWithinCategory": _r2((v / cat_total_v * 100) if cat_total_v else 0),
                    }
                    for sc, v in items
                    if float(v or 0) != 0.0
                ]

            sub_map_volume: Dict[str, List[Dict[str, Any]]] = {}
            for cat, cat_total_vol in cat_vol[fk].items():
                items = list((sub_vol[fk].get(cat) or {}).items())
                items.sort(key=lambda kv: kv[1], reverse=True)
                sub_map_volume[cat] = [
                    {
                        "subCategory": sc,
                        "volume": _r2(vol),
                        "percentageWithinCategory": _r2((vol / cat_total_vol * 100) if cat_total_vol else 0),
                    }
                    for sc, vol in items
                    if float(vol or 0) != 0.0
                ]

            data.append(
                {
                    "filter": fk,
                    "option": "Value",
                    "total": _r2(total_value),
                    "points": [
                        {
                            "category": cat,
                            "value": _r2(v),
                            "percentage": _r2(((v or 0) / total_value * 100) if total_value else 0),
                            "uom": "₹",
                            "subCategorySplit": sub_map_value.get(cat, []),
                        }
                        for cat, v in cats_sorted
                    ],
                }
            )

            # For volume option, sort by volume desc for readability
            cats_sorted_vol = sorted(cat_vol[fk].items(), key=lambda kv: kv[1], reverse=True)
            data.append(
                {
                    "filter": fk,
                    "option": "Volume",
                    "total": _r2(total_volume),
                    "points": [
                        {
                            "category": cat,
                            "volume": _r2(vol),
                            "percentage": _r2(((vol or 0) / total_volume * 100) if total_volume else 0),
                            "uom": "Ltrs",
                            "subCategorySplit": sub_map_volume.get(cat, []),
                        }
                        for cat, vol in cats_sorted_vol
                    ],
                }
            )

        return {
            "chartConfig": {
                "title": "Category wise Breakdown",
                "options": ["Value", "Volume"],
                "filters": FILTERS,
                "fy": "Apr-Mar",
            },
            "data": data,
            "meta": {"dealerId": dealer_id, "asOfDate": str(as_of_d), "distributionChannel": distributionChannel},
        }

    return await get_or_compute(cache_key, _build)

# -----------------------------
# 4) Sales by Channel
# -----------------------------
@app.get("/dealers/{dealer_id}/sales/channel-split", tags=["graphs"])
async def channel_split(
    dealer_id: str,
    asOfDate: Optional[str] = Query(None, description="YYYY-MM-DD; defaults to dataset max invoice_date"),
    distributionChannel: str = Query("All", description="Comma-separated channel ids (e.g., 11,12) or All"),
):
    """
    Sales by Channel (filter+option pairs) + per-filter xAxis ranges.
    """
    await _assert_dealer_exists(dealer_id)
    as_of_d = await _parse_as_of(asOfDate)
    ch_list = _parse_csv(distributionChannel)
    _validate_channels(ch_list)
    cache_key = await make_key("channel-split", dealer_id, as_of_d, ",".join(ch_list) if ch_list else "All")

    async def _build() -> Dict[str, Any]:
        value_col, volume_col = _metric_sum_cols()
        ch_filter_sql = f"AND CAST(channel_id AS VARCHAR) IN ({_sql_in_list(ch_list)})" if ch_list else ""

        # One parquet scan for all filters (was 5 scans per request).
        wins = [windows_for_filter(fk, as_of_d) for fk in FILTERS]
        gmin = min(w.cur_start for w in wins)
        gmax = max(w.cur_end for w in wins)

        def _dsql(d: date) -> str:
            return d.isoformat()

        sum_parts: List[str] = []
        for i, w in enumerate(wins):
            sum_parts.append(
                f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
                f"THEN COALESCE({value_col},0) ELSE 0 END) AS c{i}v"
            )
            sum_parts.append(
                f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
                f"THEN COALESCE({volume_col},0) ELSE 0 END) AS c{i}vol"
            )

        n_f = len(FILTERS)
        having_any = " OR ".join(f"(c{i}v <> 0 OR c{i}vol <> 0)" for i in range(n_f))

        q_all = f"""
        WITH _ranked AS (
          SELECT
            channel_id,
            {", ".join(sum_parts)}
          FROM {VIEW_CH}
          WHERE dealer_id = $1
            AND invoice_date BETWEEN DATE '{_dsql(gmin)}' AND DATE '{_dsql(gmax)}'
            {ch_filter_sql}
          GROUP BY 1
        )
        SELECT * FROM _ranked
        WHERE {having_any}
        """

        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(q_all, dealer_id)

        data: List[Dict[str, Any]] = []
        channel_set: Dict[str, float] = {}

        for fi, fk in enumerate(FILTERS):
            # base index after channel_id column
            base = 1 + 2 * fi
            points_value: List[Dict[str, Any]] = []
            points_volume: List[Dict[str, Any]] = []
            total_value = 0.0
            total_volume = 0.0

            for r in rows:
                ch_id = r[0]
                ch_name = _safe_channel_name(ch_id)
                v = float(r[base] or 0)
                vol = float(r[base + 1] or 0)

                total_value += v
                total_volume += vol

                # y-axis ordering uses cumulative value weight across filters
                channel_set[ch_name] = channel_set.get(ch_name, 0.0) + v

                if v != 0:
                    points_value.append({"channel": ch_name, "value": _r2(v)})
                if vol != 0:
                    points_volume.append({"channel": ch_name, "volume": _r2(vol)})

            # Keep stable ordering: by metric desc (useful for UI readability)
            points_value.sort(key=lambda p: float(p.get("value", 0.0)), reverse=True)
            points_volume.sort(key=lambda p: float(p.get("volume", 0.0)), reverse=True)

            data.append({"filter": fk, "option": "Value", "total": _r2(total_value), "points": points_value})
            data.append({"filter": fk, "option": "Volume", "total": _r2(total_volume), "points": points_volume})

        y_channels = [k for k, _ in sorted(channel_set.items(), key=lambda x: x[1], reverse=True)]

        axis_by_filter: Dict[str, Dict[str, List[str]]] = {}
        for fk in FILTERS:
            fk_value_block = next((r for r in data if r["filter"] == fk and r["option"] == "Value"), None)
            fk_volume_block = next((r for r in data if r["filter"] == fk and r["option"] == "Volume"), None)

            fk_max_value = max((float(p.get("value", 0.0)) for p in (fk_value_block["points"] if fk_value_block else [])), default=0.0)
            fk_max_volume = max((float(p.get("volume", 0.0)) for p in (fk_volume_block["points"] if fk_volume_block else [])), default=0.0)

            axis_by_filter[fk] = {
                "valueRange": _axis_ranges_equal_fmt(fk_max_value, "value"),
                "volumeRange": _axis_ranges_equal_fmt(fk_max_volume, "volume"),
            }

        return {
            "graphConfig": {
                "title": "Channel",
                "options": ["Value", "Volume"],
                "filters": FILTERS,
                "xAxis": {"label": "Value/Volume", "byFilter": axis_by_filter},
                "yAxis": {"label": "Distribution Channel", "channels": y_channels},
                "fy": "Apr-Mar",
            },
            "data": data,
            "meta": {"dealerId": dealer_id, "asOfDate": str(as_of_d), "distributionChannel": distributionChannel},
        }

    return await get_or_compute(cache_key, _build)

# -----------------------------
# 5) Sales by Sub-Brand
# -----------------------------
@app.get("/dealers/{dealer_id}/sales/subbrand-split", tags=["graphs"])
async def subbrand_split(
    dealer_id: str,
    asOfDate: Optional[str] = Query(None, description="YYYY-MM-DD; defaults to dataset max invoice_date"),
    distributionChannel: str = Query("All", description="Comma-separated channel ids (e.g., 11,12) or All"),
):
    """
    Sales by Sub-Brand (filter+option pairs) + per-filter xAxis ranges.
    """
    await _assert_dealer_exists(dealer_id)
    as_of_d = await _parse_as_of(asOfDate)
    ch_list = _parse_csv(distributionChannel)
    _validate_channels(ch_list)
    cache_key = await make_key("subbrand-split", dealer_id, as_of_d, ",".join(ch_list) if ch_list else "All")

    async def _build() -> Dict[str, Any]:
        value_col, volume_col = _metric_sum_cols()
        ch_filter_sql = f"AND CAST(channel_id AS VARCHAR) IN ({_sql_in_list(ch_list)})" if ch_list else ""

        # One parquet scan for all filters (was 5 scans per request).
        wins = [windows_for_filter(fk, as_of_d) for fk in FILTERS]
        gmin = min(w.cur_start for w in wins)
        gmax = max(w.cur_end for w in wins)

        def _dsql(d: date) -> str:
            return d.isoformat()

        sum_parts: List[str] = []
        for i, w in enumerate(wins):
            sum_parts.append(
                f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
                f"THEN COALESCE({value_col},0) ELSE 0 END) AS c{i}v"
            )
            sum_parts.append(
                f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
                f"THEN COALESCE({volume_col},0) ELSE 0 END) AS c{i}vol"
            )

        n_f = len(FILTERS)
        having_any = " OR ".join(f"(c{i}v <> 0 OR c{i}vol <> 0)" for i in range(n_f))

        q_all = f"""
        WITH _ranked AS (
          SELECT
            COALESCE(CAST(subbrand_code AS VARCHAR), 'UNKNOWN') AS subbrand_code,
            COALESCE(NULLIF(TRIM(subbrand_name), ''), 'Others') AS subbrand_name,
            {", ".join(sum_parts)}
          FROM {VIEW_SB}
          WHERE dealer_id = $1
            AND invoice_date BETWEEN DATE '{_dsql(gmin)}' AND DATE '{_dsql(gmax)}'
            {ch_filter_sql}
          GROUP BY 1,2
        )
        SELECT * FROM _ranked
        WHERE {having_any}
        """

        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(q_all, dealer_id)

        data: List[Dict[str, Any]] = []
        sb_set: Dict[str, float] = {}

        for fi, fk in enumerate(FILTERS):
            base = 2 + 2 * fi
            points_value: List[Dict[str, Any]] = []
            points_volume: List[Dict[str, Any]] = []
            total_value = 0.0
            total_volume = 0.0

            for r in rows:
                sb_code = str(r[0]).replace(".0", "")
                sb_name = _norm_subbrand_name(r[1])
                v = float(r[base] or 0)
                vol = float(r[base + 1] or 0)

                total_value += v
                total_volume += vol

                sb_set[sb_name] = sb_set.get(sb_name, 0.0) + v

                if v != 0:
                    points_value.append({"subBrandCode": sb_code, "subBrandName": sb_name, "value": _r2(v)})
                if vol != 0:
                    points_volume.append({"subBrandCode": sb_code, "subBrandName": sb_name, "volume": _r2(vol)})

            points_value.sort(key=lambda p: float(p.get("value", 0.0)), reverse=True)
            points_volume.sort(key=lambda p: float(p.get("volume", 0.0)), reverse=True)

            data.append({"filter": fk, "option": "Value", "total": _r2(total_value), "points": points_value})
            data.append({"filter": fk, "option": "Volume", "total": _r2(total_volume), "points": points_volume})

        y_subbrands = [k for k, _ in sorted(sb_set.items(), key=lambda x: x[1], reverse=True)]

        axis_by_filter: Dict[str, Dict[str, List[str]]] = {}
        for fk in FILTERS:
            fk_value_block = next((r for r in data if r["filter"] == fk and r["option"] == "Value"), None)
            fk_volume_block = next((r for r in data if r["filter"] == fk and r["option"] == "Volume"), None)

            fk_max_value = max((float(p.get("value", 0.0)) for p in (fk_value_block["points"] if fk_value_block else [])), default=0.0)
            fk_max_volume = max((float(p.get("volume", 0.0)) for p in (fk_volume_block["points"] if fk_volume_block else [])), default=0.0)

            axis_by_filter[fk] = {
                "valueRange": _axis_ranges_equal_fmt(fk_max_value, "value"),
                "volumeRange": _axis_ranges_equal_fmt(fk_max_volume, "volume"),
            }

        return {
            "graphConfig": {
                "title": "Sales by Sub-Brand",
                "options": ["Value", "Volume"],
                "filters": FILTERS,
                "xAxis": {"label": "Value/Volume", "byFilter": axis_by_filter},
                "yAxis": {"label": "Sub Brand", "categories": y_subbrands},
                "fy": "Apr-Mar",
            },
            "data": data,
            "meta": {"dealerId": dealer_id, "asOfDate": str(as_of_d), "distributionChannel": distributionChannel},
        }

    return await get_or_compute(cache_key, _build)

# -----------------------------
# 6) Sales Analytics
# -----------------------------
@app.get("/dealers/{dealer_id}/sales/analytics", tags=["graphs"])
async def sales_analytics(
    dealer_id: str,
    asOfDate: Optional[str] = Query(None, description="YYYY-MM-DD; defaults to dataset max invoice_date"),
    distributionChannel: str = Query("All", description="Comma-separated channel ids (e.g., 11,12) or All"),
):
    """
    Sales Analytics

    Output:
    {
      data: {
        Value: { MTD: {previous,current,growthPercentage}, ... },
        Volume:{ ... }
      }
    }
    Includes all 5 filters.
    """
    await _assert_dealer_exists(dealer_id)
    as_of_d = await _parse_as_of(asOfDate)
    ch_list = _parse_csv(distributionChannel)
    _validate_channels(ch_list)
    cache_key = await make_key("analytics", dealer_id, as_of_d, ",".join(ch_list) if ch_list else "All")

    async def _build() -> Dict[str, Any]:
        value_col, volume_col = _metric_sum_cols()
        ch_filter_sql = f"AND CAST(channel_id AS VARCHAR) IN ({_sql_in_list(ch_list)})" if ch_list else ""

        # Single scan over channel parquet (was 20 queries per request).
        wins = [windows_for_filter(fk, as_of_d) for fk in FILTERS]
        gmin = min(min(w.cur_start, w.prev_start) for w in wins)
        gmax = max(max(w.cur_end, w.prev_end) for w in wins)

        def _dsql(d: date) -> str:
            return d.isoformat()

        v_parts: List[str] = []
        vol_parts: List[str] = []
        for w in wins:
            v_parts.append(
                f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
                f"THEN COALESCE({value_col},0) ELSE 0 END)"
            )
            v_parts.append(
                f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.prev_start)}' AND DATE '{_dsql(w.prev_end)}' "
                f"THEN COALESCE({value_col},0) ELSE 0 END)"
            )
        for w in wins:
            vol_parts.append(
                f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
                f"THEN COALESCE({volume_col},0) ELSE 0 END)"
            )
            vol_parts.append(
                f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.prev_start)}' AND DATE '{_dsql(w.prev_end)}' "
                f"THEN COALESCE({volume_col},0) ELSE 0 END)"
            )

        q_an = f"""
        SELECT {", ".join(v_parts + vol_parts)}
        FROM {VIEW_CH}
        WHERE dealer_id = $1
          AND invoice_date BETWEEN DATE '{_dsql(gmin)}' AND DATE '{_dsql(gmax)}'
          {ch_filter_sql}
        """
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(q_an, dealer_id)
        if row is None:
            row = [0.0] * 20

        out: Dict[str, Dict[str, Any]] = {"Value": {}, "Volume": {}}
        for i, fk in enumerate(FILTERS):
            cur_v = float(row[2 * i] or 0)
            prev_v = float(row[2 * i + 1] or 0)
            out["Value"][fk] = {
                "previous": _r2(prev_v),
                "current": _r2(cur_v),
                "growthPercentage": _r2(_growth_pct(cur_v, prev_v)),
            }
        for i, fk in enumerate(FILTERS):
            cur_vol = float(row[10 + 2 * i] or 0)
            prev_vol = float(row[10 + 2 * i + 1] or 0)
            out["Volume"][fk] = {
                "previous": _r2(prev_vol),
                "current": _r2(cur_vol),
                "growthPercentage": _r2(_growth_pct(cur_vol, prev_vol)),
            }

        return {"data": out, "meta": {"dealerId": dealer_id, "asOfDate": str(as_of_d), "distributionChannel": distributionChannel}}

    return await get_or_compute(cache_key, _build)


# -----------------------------
# 7) Product Sales Report Search (Filters + Sort + Pagination)
# -----------------------------
@app.get("/dealers/{dealer_id}/sales/products/search", tags=["reports"])
async def product_sales_report_search(
    dealer_id: str,
    periodType: str = Query("MTD", description="MTD | YTD | QTD | PREVIOUS MONTH | PREVIOUS QUARTER | CUSTOM"),
    asOfDate: Optional[str] = Query(None, description="YYYY-MM-DD; used for non-CUSTOM windows"),
    # Custom range only
    startDate: Optional[str] = Query(None, description="YYYY-MM-DD (required for CUSTOM)"),
    endDate: Optional[str] = Query(None, description="YYYY-MM-DD (required for CUSTOM)"),
    # Filters (comma-separated multi-select)
    category: str = Query("All", description="Comma-separated category names or All. Values = Collaterals, Colorants, Company PS, Enamels, Exterior, Inst. Ext. Waterproofing Spl, Institutional Exterior Paints Regular, Institutional Exterior Waterproofing Reg, Institutional Interior Paints Regular, Institutional Metal Regular, Interior, Painting Tools, Unknown, Waterproofing, Wood Paints"),
    subBrand: str = Query("All", description="Comma-separated sub-brand names or All. Values = Alldry, Allwood, Allwood Pro, Artist, Calista, Collaterals,One, Others, Prime, Sample Kit, Style"),
    distributionChannel: str = Query("All", description="Comma-separated channel ids (as strings) or All. Values = 10, 11, 12, 21"),
    # Sort & pagination
    sortBy: SortBy = Query("value", description="value | volume | growth"),
    sortOrder: SortOrder = Query("desc", description="asc | desc"),
    downloadReport: bool = Query(False, description="If true, returns ALL rows (ignores pagination)"),
    page: int = Query(0, ge=0, description="0-based page index: 0=first page"),
    pageSize: int = Query(25, ge=1, le=200),
):
    """
    Product Sales Report Search
    - category/subBrand/channel accept comma-separated multi-selects
      Example:
        category=Interior,Exterior
        subBrand=One,Calista
        channel=11,12
    - 'All' means no filter for that dimension
    - Returns VALID FILTER VALUES from DB (no misses)
    """
    await _assert_dealer_exists(dealer_id)
    as_of_d = await _parse_as_of(asOfDate)
    p = (periodType or "").upper().strip()
    req_cache_key = await make_key(
        "products-search",
        dealer_id,
        p,
        as_of_d,
        startDate or "",
        endDate or "",
        category,
        subBrand,
        distributionChannel,
        sortBy,
        sortOrder,
        downloadReport,
        page,
        pageSize,
    )

    async def _build() -> Dict[str, Any]:
        channel_param = distributionChannel

        # -----------------------------
        # Error helper (structured)
        # -----------------------------
        def _bad_request(error_code: str, message: str, *, hint: str = "", details: Dict[str, Any] | None = None):
            payload = {
                "errorCode": error_code,
                "message": message,
            }
            if hint:
                payload["hint"] = hint
            if details:
                payload["details"] = details
            # Keep the same error body; only align status to validation-style 422.
            raise HTTPException(status_code=422, detail=payload)

        # -----------------------------
        # CSV parsing helpers
        # -----------------------------
        def _parse_csv(raw: str) -> List[str]:
            if raw is None:
                return []
            parts = [x.strip() for x in str(raw).split(",") if x.strip()]
            if any(p.lower() == "all" for p in parts):
                return []
            # de-dupe while preserving order
            seen = set()
            out = []
            for x in parts:
                k = x.lower()
                if k not in seen:
                    out.append(x)
                    seen.add(k)
            return out

        def _sql_in_list(values: List[str]) -> str:
            return ",".join("'" + v.replace("'", "''") + "'" for v in values)

        categories = _parse_csv(category)
        subbrands = _parse_csv(subBrand)
        channels = _parse_csv(channel_param)

        # -----------------------------
        # Period window validation / build
        # -----------------------------
        if p == "CUSTOM":
            if not startDate or not endDate:
                _bad_request(
                    "CUSTOM_DATES_REQUIRED",
                    "startDate and endDate are required for periodType=CUSTOM",
                    hint="Example: periodType=CUSTOM&startDate=2025-10-01&endDate=2025-10-31",
                    details={"startDate": startDate, "endDate": endDate},
                )
            try:
                cur_start = datetime.strptime(startDate, "%Y-%m-%d").date()
                cur_end = datetime.strptime(endDate, "%Y-%m-%d").date()
            except ValueError:
                _bad_request(
                    "INVALID_DATE_FORMAT",
                    "startDate/endDate must be in YYYY-MM-DD format",
                    hint="Example: 2025-10-31",
                    details={"startDate": startDate, "endDate": endDate},
                )

            if cur_start > cur_end:
                _bad_request(
                    "INVALID_DATE_RANGE",
                    "startDate cannot be after endDate",
                    hint="Swap the dates or correct the range.",
                    details={"startDate": str(cur_start), "endDate": str(cur_end)},
                )

            # comparison = same range last year (simple shift, clamp day)
            def _shift_yoy(d: date) -> date:
                try:
                    return date(d.year - 1, d.month, d.day)
                except ValueError:
                    return date(d.year - 1, d.month, 28)

            prev_start = _shift_yoy(cur_start)
            prev_end = _shift_yoy(cur_end)

            class _W:
                def __init__(self, cs: date, ce: date, ps: date, pe: date):
                    self.cur_start, self.cur_end, self.prev_start, self.prev_end = cs, ce, ps, pe

            w = _W(cur_start, cur_end, prev_start, prev_end)
        else:
            if p not in {"MTD", "YTD", "QTD", "PREVIOUS MONTH", "PREVIOUS QUARTER"}:
                _bad_request(
                    "UNSUPPORTED_PERIOD",
                    f"Unsupported periodType: {periodType}",
                    hint="Allowed: MTD,YTD,QTD,PREVIOUS MONTH,PREVIOUS QUARTER,CUSTOM",
                    details={"periodType": periodType},
                )
            w = windows_for_filter(p, as_of_d)

        value_col, volume_col = _metric_sum_cols()

        # -----------------------------
        # VALID FILTER VALUES (dealer-scoped) from DB
        # -----------------------------
        q_valid = f"""
        SELECT
          ARRAY(SELECT DISTINCT COALESCE(category_name, 'Unknown') FROM {VIEW_BASE} WHERE dealer_id = $1 ORDER BY 1) AS categories,
          ARRAY(SELECT DISTINCT COALESCE(subbrand_name, 'Others')  FROM {VIEW_BASE} WHERE dealer_id = $1 ORDER BY 1) AS subbrands,
          ARRAY(SELECT DISTINCT CAST(channel_id AS TEXT)           FROM {VIEW_BASE} WHERE dealer_id = $1 ORDER BY 1) AS channels
        """
        valid_filters_cache_key = await make_key("valid-filters", dealer_id)
        valid_cached_raw = await cache_get(valid_filters_cache_key)
        if valid_cached_raw is None:
            pool = await get_pool()
            async with pool.acquire() as conn:
                vrow = await conn.fetchrow(q_valid, dealer_id)
            cats = list(vrow[0] or []) if vrow else []
            sbs  = list(vrow[1] or []) if vrow else []
            chs  = list(vrow[2] or []) if vrow else []
            await cache_set(valid_filters_cache_key, json.dumps([cats, sbs, chs]), _VALID_FILTERS_TTL)
        else:
            cats, sbs, chs = json.loads(valid_cached_raw)

        # If dealer has no rows at all, return a clear error (otherwise consumers get empty/null confusion)
        if (cats is None and sbs is None and chs is None):
            _bad_request(
                "DEALER_NOT_FOUND_OR_NO_DATA",
                "No data found for this dealer_id in processed dataset.",
                hint="Verify dealer_id exists in the parquet or rebuild processed tables.",
                details={"dealerId": dealer_id},
            )

        valid_categories = list(cats or [])
        valid_subbrands = list(sbs or [])
        # Keep dealer-scoped channel list for UI/filter discoverability,
        # but validate requested channel ids against documented global allowed ids.
        valid_channels = [str(c).replace(".0", "").strip() for c in list(chs or [])]
        valid_channels_for_validation = ALLOWED_CHANNEL_IDS

        response_filters = {
            "category": ["All"] + valid_categories,
            "subBrand": ["All"] + valid_subbrands,
            "channel": ["All"] + valid_channels,
        }

        # -----------------------------
        # Validate requested filters are actually allowed
        # (so caller instantly knows what's wrong)
        # -----------------------------
        def _validate_requested(requested: List[str], valid: List[str], field: str):
            if not requested:
                return
            valid_lc = {v.lower() for v in valid}
            bad = [x for x in requested if x.lower() not in valid_lc]
            if bad:
                bad_safe = [_sanitize_for_message(x) for x in bad]
                _bad_request(
                    "INVALID_FILTER_VALUE",
                    f"Invalid value(s) for {field}: {', '.join(bad_safe)}",
                    hint=f"Use values from filters.{field} in the response.",
                    details={
                        "field": field,
                        "invalid": bad_safe,
                        "validSample": valid[:50],  # keep it readable
                    },
                )

        # Documented OpenAPI categories: accept even if dealer has no rows for that category (empty 200).
        _validate_requested(categories, ALLOWED_CATEGORY_NAMES, "category")
        if categories:
            categories = _canonicalize_category_filters(categories)
        # Documented OpenAPI subBrands: accept even if dealer has no rows for that brand (empty 200).
        _validate_requested(subbrands, ALLOWED_SUBBRAND_NAMES, "subBrand")
        if subbrands:
            subbrands = _canonicalize_subbrand_filters(subbrands)
        _validate_requested(channels, valid_channels_for_validation, "channel")

        # Sorting
        sort_dir = "ASC" if sortOrder == "asc" else "DESC"
        sort_col = {"value": "cur_value", "volume": "cur_volume", "growth": "growth_pct"}[sortBy]
        offset = page * pageSize

        # One bounded parquet read for this report: union of current + comparison windows.
        # (Avoids 3+ full scans of dealer_day_baseproduct per request under concurrent load.)
        def _dsql_search(d: date) -> str:
            return d.isoformat()

        gmin = min(w.cur_start, w.prev_start)
        gmax = max(w.cur_end, w.prev_end)
        dim_sql = ""
        if categories:
            dim_sql += f" AND COALESCE(category_name,'Unknown') IN ({_sql_in_list(categories)})"
        if subbrands:
            dim_sql += f" AND COALESCE(subbrand_name,'Others') IN ({_sql_in_list(subbrands)})"
        if channels:
            dim_sql += f" AND CAST(channel_id AS VARCHAR) IN ({_sql_in_list([str(x) for x in channels])})"

        base_cte = f"""
        base AS (
          SELECT
            CAST(invoice_date AS DATE) AS invoice_date,
            COALESCE(CAST(baseproduct_id AS VARCHAR), 'UNKNOWN') AS productCode,
            COALESCE(baseproduct_name, 'Unknown')               AS productName,
            COALESCE(category_code, 'UNKNOWN')                  AS categoryCode,
            COALESCE(category_name, 'Unknown')                  AS categoryName,
            COALESCE(subbrand_code, 'UNKNOWN')                  AS subBrandCode,
            COALESCE(subbrand_name, 'Others')                   AS subBrandName,
            channel_id                                          AS channel_id_raw,
            CAST(channel_id AS VARCHAR)                         AS distributionChannel,
            COALESCE({value_col}, 0)                            AS v,
            COALESCE({volume_col}, 0)                           AS vol
          FROM {VIEW_BASE}
          WHERE dealer_id = $1
            AND invoice_date BETWEEN DATE '{_dsql_search(gmin)}' AND DATE '{_dsql_search(gmax)}'
            {dim_sql}
        )"""

        # -----------------------------
        # Count distinct products (cur ∪ prev) via single base scan
        # -----------------------------
        q_count = f"""
        WITH {base_cte},
        cur_codes AS (
          SELECT DISTINCT productCode
          FROM base
          WHERE invoice_date BETWEEN DATE '{_dsql_search(w.cur_start)}' AND DATE '{_dsql_search(w.cur_end)}'
        ),
        prev_codes AS (
          SELECT DISTINCT productCode
          FROM base
          WHERE invoice_date BETWEEN DATE '{_dsql_search(w.prev_start)}' AND DATE '{_dsql_search(w.prev_end)}'
        ),
        universe AS (
          SELECT productCode FROM cur_codes
          UNION
          SELECT productCode FROM prev_codes
        )
        SELECT COUNT(*) FROM universe;
        """
        pool = await get_pool()
        async with pool.acquire() as conn:
            cnt_row = await conn.fetchrow(q_count, dealer_id)
        total_rows = int(cnt_row[0] or 0) if cnt_row else 0
        total_pages = int(math.ceil(total_rows / pageSize)) if pageSize > 0 else 0

        # Short-circuit huge/out-of-bounds pages to avoid expensive OFFSET scans.
        max_safe_offset = int(os.getenv("MAX_SAFE_OFFSET", "1000000"))
        is_out_of_bounds = total_rows == 0 or offset >= total_rows
        if not downloadReport and (is_out_of_bounds or offset > max_safe_offset):
            return {
                "periodType": p,
                "filters": response_filters,  # full valid lists from DB (dealer-scoped)
                "outputColumns": [
                    "productCode",
                    "productName",
                    "growth",
                    "value",
                    "volume",
                    "uom",
                    "previousValue",
                    "previousVolume",
                    "categoryCode",
                    "categoryName",
                    "subBrandCode",
                    "subBrandName",
                    "distributionChannel",
                    "distributionChannelName",
                ],
                "pagination": {
                    "page": page,
                    "pageSize": pageSize,
                    "totalRows": total_rows,
                    "totalPages": total_pages,
                    "hasNext": False,
                    "hasPrev": page > 0,
                },
                "window": {
                    "current": {"start": str(w.cur_start), "end": str(w.cur_end)},
                    "comparison": {"start": str(w.prev_start), "end": str(w.prev_end)},
                    "comparisonType": "YoY",
                },
                "data": [],
                "totals": {"value": 0.0, "volume": 0.0},
                "meta": {
                    "dealerId": dealer_id,
                    "asOfDate": str(as_of_d),
                    "requested": {
                        "periodType": periodType,
                        "asOfDate": asOfDate,
                        "startDate": startDate,
                        "endDate": endDate,
                        "category": category,
                        "subBrand": subBrand,
                        "channel": channel_param,
                        "sortBy": sortBy,
                        "sortOrder": sortOrder,
                        "downloadReport": downloadReport,
                        "page": page,
                        "pageSize": pageSize,
                    },
                    "parsed": {
                        "category": categories,
                        "subBrand": subbrands,
                        "channel": channels,
                    },
                },
            }

        # -----------------------------
        # Main query (cur + prev join) — reuse `base` CTE: one scan + inlined totals/count
        # -----------------------------
        limit_offset_sql = ""
        if not downloadReport:
            limit_offset_sql = f"LIMIT {int(pageSize)} OFFSET {int(offset)}"
        q = f"""
        WITH {base_cte},
        cur AS (
          SELECT
            productCode,
            productName,
            categoryCode,
            categoryName,
            subBrandCode,
            subBrandName,
            distributionChannel,
            SUM(v)   AS cur_value,
            SUM(vol) AS cur_volume
          FROM base
          WHERE invoice_date BETWEEN DATE '{_dsql_search(w.cur_start)}' AND DATE '{_dsql_search(w.cur_end)}'
          GROUP BY 1,2,3,4,5,6,7
        ),
        prev AS (
          SELECT
            productCode,
            MAX(productName) AS productName,
            MAX(categoryCode) AS categoryCode,
            MAX(categoryName) AS categoryName,
            MAX(subBrandCode) AS subBrandCode,
            MAX(subBrandName) AS subBrandName,
            CAST(MAX(channel_id_raw) AS VARCHAR) AS distributionChannel,
            SUM(v)   AS prev_value,
            SUM(vol) AS prev_volume
          FROM base
          WHERE invoice_date BETWEEN DATE '{_dsql_search(w.prev_start)}' AND DATE '{_dsql_search(w.prev_end)}'
          GROUP BY 1
        ),
        universe AS (
          SELECT productCode FROM cur
          UNION
          SELECT productCode FROM prev
        ),
        joined AS (
          SELECT
            u.productCode,
            COALESCE(c.productName, p.productName, 'Unknown') AS productName,
            COALESCE(c.categoryCode, p.categoryCode, 'UNKNOWN') AS categoryCode,
            COALESCE(c.categoryName, p.categoryName, 'Unknown') AS categoryName,
            COALESCE(c.subBrandCode, p.subBrandCode, 'UNKNOWN') AS subBrandCode,
            COALESCE(c.subBrandName, p.subBrandName, 'Others') AS subBrandName,
            COALESCE(c.distributionChannel, p.distributionChannel, 'UNKNOWN') AS distributionChannel,
            COALESCE(c.cur_value, 0)  AS cur_value,
            COALESCE(c.cur_volume, 0) AS cur_volume,
            COALESCE(p.prev_value, 0) AS prev_value,
            COALESCE(p.prev_volume,0) AS prev_volume,
            {_growth_pct_sql("c.cur_value", "p.prev_value")} AS growth_pct
          FROM universe u
          LEFT JOIN cur  c USING (productCode)
          LEFT JOIN prev p USING (productCode)
        ),
        counts AS (
          SELECT COUNT(*)::BIGINT AS c FROM joined
        ),
        totals AS (
          SELECT
            COALESCE(SUM(v), 0)   AS total_value,
            COALESCE(SUM(vol), 0) AS total_volume
          FROM base
          WHERE invoice_date BETWEEN DATE '{_dsql_search(w.cur_start)}' AND DATE '{_dsql_search(w.cur_end)}'
        )
        SELECT
          j.productCode,
          j.productName,
          j.categoryCode,
          j.categoryName,
          j.subBrandCode,
          j.subBrandName,
          j.distributionChannel,
          j.cur_value,
          j.cur_volume,
          j.prev_value,
          j.prev_volume,
          j.growth_pct,
          cnt.c         AS __total_rows,
          t.total_value AS __total_value,
          t.total_volume AS __total_volume
        FROM joined j
        CROSS JOIN counts cnt
        CROSS JOIN totals t
        ORDER BY {sort_col} {sort_dir} NULLS LAST
        {limit_offset_sql};
        """

        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(q, dealer_id)

        if rows:
            totals = {"value": _r2(rows[0][-2]), "volume": _r2(rows[0][-1])}
        else:
            totals = {"value": 0.0, "volume": 0.0}

        data: List[Dict[str, Any]] = []
        for (
            productCode,
            productName,
            categoryCode,
            categoryName,
            subBrandCode,
            subBrandName,
            row_channel_id,
            cur_value,
            cur_volume,
            prev_value,
            prev_volume,
            growth_pct,
            _meta_total_rows,
            _meta_tv,
            _meta_tvol,
        ) in rows:
            data.append(
                {
                    "productCode": str(productCode),
                    "productName": str(productName),

                    "categoryCode": str(categoryCode).replace('.0',''),
                    "categoryName": str(categoryName),

                    "subBrandCode": str(subBrandCode).replace('.0',''),
                    "subBrandName": str(subBrandName),

                    "distributionChannel": str(row_channel_id),
                    "distributionChannelName": _safe_channel_name(row_channel_id),

                    "value": _r2(cur_value),
                    "volume": _r2(cur_volume),
                    "uom": "Ltrs",

                    "previousValue": _r2(prev_value),
                    "previousVolume": _r2(prev_volume),
                    "growth": _r2(growth_pct)
                }
            )

        result = {
            "periodType": p,
            "filters": response_filters,  # full valid lists from DB (dealer-scoped)
            "outputColumns": [
                "productCode",
                "productName",
                "growth",
                "value",
                "volume",
                "uom",
                "previousValue",
                "previousVolume",
                "categoryCode",
                "categoryName",
                "subBrandCode",
                "subBrandName",
                "distributionChannel",
                "distributionChannelName",
            ],
            "pagination": {
                "page": page if not downloadReport else 0,
                "pageSize": pageSize if not downloadReport else total_rows,
                "totalRows": total_rows,
                "totalPages": (total_pages if not downloadReport else (1 if total_rows > 0 else 0)),
                "hasNext": (not downloadReport) and (page + 1 < total_pages),
                "hasPrev": (not downloadReport) and (page > 0),
            },
            "window": {
                "current": {"start": str(w.cur_start), "end": str(w.cur_end)},
                "comparison": {"start": str(w.prev_start), "end": str(w.prev_end)},
                "comparisonType": "YoY",
            },
            "data": data,
            "totals": totals,
            "meta": {
                "dealerId": dealer_id,
                "asOfDate": str(as_of_d),
                "requested": {
                    "periodType": periodType,
                    "asOfDate": asOfDate,
                    "startDate": startDate,
                    "endDate": endDate,
                    "category": category,   # raw CSV string
                    "subBrand": subBrand,   # raw CSV string
                    "channel": channel_param,     # raw CSV string
                    "sortBy": sortBy,
                    "sortOrder": sortOrder,
                    "downloadReport": downloadReport,
                    "page": page,
                    "pageSize": pageSize,
                },
                "parsed": {
                    "category": categories,
                    "subBrand": subbrands,
                    "channel": channels,
                },
            },
        }
        return result

    return await get_or_compute(req_cache_key, _build)


app.include_router(cart_recs_router)
