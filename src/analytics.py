"""
analytics.py — fire-and-forget request metrics in Redis.

All writes are best-effort; if Redis is down they silently fail.
Reads degrade gracefully to empty data.

Redis key schema
────────────────
analytics:day:{YYYYMMDD}          Hash — all per-day counters (30-day TTL)
analytics:all_time                 Hash — lifetime counters (no TTL)
analytics:day:{YYYYMMDD}:dealers   Sorted set — requests per dealer (30-day TTL)

Hash fields
───────────
req:total:count                    total requests for the day
req:{endpoint}:count               calls to this endpoint
req:{endpoint}:ms_sum              sum of duration_ms
req:{endpoint}:ms_count            calls included in ms_sum (avg = ms_sum/ms_count)
req:{endpoint}:slow_2s             responses > 2s
req:{endpoint}:slow_10s            responses > 10s
req:{endpoint}:err:{status}        non-2xx responses by status code
cache:hit / cache:miss             Redis cache events
filter:channel:{value}             distributionChannel usage (effective value)
filter:period:{value}              periodType usage (product_search)

analytics:all_time carries the same fields as a day hash, minus the per-dealer
set. ms_count exists because all_time accumulated plain counts long before
timing was recorded — dividing ms_sum by count would understate the average
forever, so averages use ms_count as the denominator.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

_DAY_TTL = 30 * 86400  # 30 days in seconds

# Map URL path → short endpoint name used in all Redis keys
_PATH_PATTERNS: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"^/dealers/[^/]+/sales/overall-summary"),   "overall_summary"),
    (re.compile(r"^/dealers/[^/]+/sales/top-products"),      "top_products"),
    (re.compile(r"^/dealers/[^/]+/sales/category-breakdown"),"category_breakdown"),
    (re.compile(r"^/dealers/[^/]+/sales/channel-split"),     "channel_split"),
    (re.compile(r"^/dealers/[^/]+/sales/subbrand-split"),    "subbrand_split"),
    (re.compile(r"^/dealers/[^/]+/sales/analytics"),         "analytics"),
    (re.compile(r"^/dealers/[^/]+/sales/products/search"),   "product_search"),
    (re.compile(r"^/health$"),                               "health"),
]

# Endpoints that accept distributionChannel (all dealer routes).
_FILTERABLE_ENDPOINTS = (
    "overall_summary", "top_products", "category_breakdown",
    "channel_split", "subbrand_split", "analytics", "product_search",
)

# Rendered by /internal/stats. Matches analytics_flush._KNOWN_ENDPOINTS so the
# Postgres rollup and the live view cover the same traffic.
_KNOWN_ENDPOINTS = list(_FILTERABLE_ENDPOINTS) + ["health", "other"]

_ALLOWED_CHANNEL_IDS = ("10", "11", "12", "21")
_ALLOWED_PERIODS = (
    "MTD", "QTD", "YTD", "PREVIOUS MONTH", "PREVIOUS QUARTER", "CUSTOM",
)


def _norm_channel(raw: str) -> Optional[str]:
    """Collapse a distributionChannel param to a bounded set of field names.

    The raw value is client-controlled and becomes a Redis hash field, and the
    all_time hash never expires — so anything unrecognised buckets to 'invalid'
    instead of minting a new permanent field per distinct input.
    """
    parts = [x.strip() for x in str(raw).split(",") if x.strip()]
    if not parts:
        return None
    if any(x.lower() == "all" for x in parts):
        return "All"
    known = sorted({x for x in parts if x in _ALLOWED_CHANNEL_IDS})
    return ",".join(known) if known else "invalid"


def _norm_period(raw: str) -> Optional[str]:
    """Same bounding rule as _norm_channel, for periodType."""
    v = str(raw).strip().upper()
    if not v:
        return None
    return v if v in _ALLOWED_PERIODS else "invalid"


# Cache hit/miss counts accumulated in-process by mark_cache() and drained into
# the next record_request() pipeline, so tracking them costs no extra Redis
# round-trip per request.
_pending_cache_hits = 0
_pending_cache_misses = 0


def mark_cache(hit: bool) -> None:
    """Record a cache hit or miss. Synchronous, in-process, never blocks."""
    global _pending_cache_hits, _pending_cache_misses
    if hit:
        _pending_cache_hits += 1
    else:
        _pending_cache_misses += 1


def _endpoint_name(path: str) -> str:
    for pattern, name in _PATH_PATTERNS:
        if pattern.match(path):
            return name
    return "other"


def _dealer_id_from_path(path: str) -> Optional[str]:
    parts = path.split("/")
    if len(parts) > 2 and parts[1] == "dealers":
        return parts[2]
    return None


async def record_request(
    path: str,
    duration_ms: int,
    status_code: int,
    params: Dict[str, str],
) -> None:
    """Record one request. Called fire-and-forget from AnalyticsMiddleware."""
    global _pending_cache_hits, _pending_cache_misses
    from src.cache import _get_redis, _cb_is_open
    if _cb_is_open():
        return

    hits = misses = 0
    try:
        r = _get_redis()
        today = date.today().strftime("%Y%m%d")
        day_key = f"analytics:day:{today}"
        all_key = "analytics:all_time"
        ep = _endpoint_name(path)
        dealer_id = _dealer_id_from_path(path)
        ms = max(0, duration_ms)

        pipe = r.pipeline(transaction=False)

        # Same counters for today and for all time. all_time previously tracked
        # only counts, which rendered as "0ms, no errors" in /internal/stats.
        for k in (day_key, all_key):
            pipe.hincrby(k, "req:total:count", 1)
            pipe.hincrby(k, f"req:{ep}:count", 1)
            pipe.hincrby(k, f"req:{ep}:ms_sum", ms)
            pipe.hincrby(k, f"req:{ep}:ms_count", 1)

            if duration_ms > 2000:
                pipe.hincrby(k, f"req:{ep}:slow_2s", 1)
            if duration_ms > 10000:
                pipe.hincrby(k, f"req:{ep}:slow_10s", 1)

            if status_code >= 400:
                pipe.hincrby(k, f"req:{ep}:err:{status_code}", 1)

        # Filter usage. An absent param still exercises the server-side default,
        # so record the effective value — otherwise roughly half the traffic
        # contributes nothing and top_channels reads as an undercount.
        ch_raw = params.get("distributionChannel")
        if ch_raw is not None:
            ch = _norm_channel(ch_raw)
        else:
            ch = "All" if ep in _FILTERABLE_ENDPOINTS else None
        if ch:
            pipe.hincrby(day_key, f"filter:channel:{ch}", 1)
            pipe.hincrby(all_key, f"filter:channel:{ch}", 1)

        # The param is periodType; this read used to be params.get("period"),
        # which matched no endpoint, so top_periods was always empty.
        period_raw = params.get("periodType")
        if period_raw is not None:
            period = _norm_period(period_raw)
        else:
            period = "MTD" if ep == "product_search" else None
        if period:
            pipe.hincrby(day_key, f"filter:period:{period}", 1)
            pipe.hincrby(all_key, f"filter:period:{period}", 1)

        # Cache hits/misses accumulated since the last flush.
        hits, misses = _pending_cache_hits, _pending_cache_misses
        _pending_cache_hits = 0
        _pending_cache_misses = 0
        if hits:
            pipe.hincrby(day_key, "cache:hit", hits)
            pipe.hincrby(all_key, "cache:hit", hits)
        if misses:
            pipe.hincrby(day_key, "cache:miss", misses)
            pipe.hincrby(all_key, "cache:miss", misses)

        # Top-dealers sorted set (ZINCRBY is atomic)
        if dealer_id:
            dealers_key = f"analytics:day:{today}:dealers"
            pipe.zincrby(dealers_key, 1, dealer_id)
            pipe.expire(dealers_key, _DAY_TTL)

        # Only the day hash expires; all_time is cumulative by design.
        pipe.expire(day_key, _DAY_TTL)
        await pipe.execute()

    except Exception as exc:
        # Put the drained counts back so a failed flush does not lose them.
        _pending_cache_hits += hits
        _pending_cache_misses += misses
        log.debug("analytics.record_request failed: %s", exc)


async def get_stats() -> Dict[str, Any]:
    """Read analytics from Redis. Returned by /internal/stats."""
    from src.cache import _get_redis
    try:
        r = _get_redis()
        today = date.today().strftime("%Y%m%d")

        today_raw, all_time_raw, top_dealers_raw = await asyncio.gather(
            r.hgetall(f"analytics:day:{today}"),
            r.hgetall("analytics:all_time"),
            r.zrevrange(f"analytics:day:{today}:dealers", 0, 14, withscores=True),
        )

        top_dealers = {d: int(s) for d, s in top_dealers_raw}

        return {
            "today": {**_parse_day(today_raw), "top_dealers": top_dealers},
            "all_time": _parse_day(all_time_raw),
        }
    except Exception as exc:
        log.warning("analytics.get_stats failed: %s", exc)
        return {"error": "analytics unavailable", "detail": str(exc)}


def _parse_day(raw: Dict[str, str]) -> Dict[str, Any]:
    total = int(raw.get("req:total:count", 0))
    hits = int(raw.get("cache:hit", 0))
    misses = int(raw.get("cache:miss", 0))
    cache_total = hits + misses

    by_endpoint: Dict[str, Any] = {}
    for ep in _KNOWN_ENDPOINTS:
        count = int(raw.get(f"req:{ep}:count", 0))
        if count == 0:
            continue
        ms_sum = int(raw.get(f"req:{ep}:ms_sum", 0))
        # Falls back to count for history recorded before ms_count existed.
        ms_count = int(raw.get(f"req:{ep}:ms_count", 0)) or count
        errors: Dict[str, int] = {}
        for k, v in raw.items():
            if k.startswith(f"req:{ep}:err:"):
                errors[k.rsplit(":", 1)[-1]] = int(v)
        by_endpoint[ep] = {
            "count": count,
            "avg_ms": round(ms_sum / ms_count) if ms_count else 0,
            "slow_2s": int(raw.get(f"req:{ep}:slow_2s", 0)),
            "slow_10s": int(raw.get(f"req:{ep}:slow_10s", 0)),
            "errors": errors,
        }

    channels: Dict[str, int] = {}
    periods: Dict[str, int] = {}
    for k, v in raw.items():
        if k.startswith("filter:channel:"):
            channels[k[len("filter:channel:"):]] = int(v)
        elif k.startswith("filter:period:"):
            periods[k[len("filter:period:"):]] = int(v)

    return {
        "total_requests": total,
        "cache": {
            "hits": hits,
            "misses": misses,
            "hit_rate": round(hits / cache_total, 3) if cache_total else None,
        },
        "by_endpoint": by_endpoint,
        "top_channels": dict(sorted(channels.items(), key=lambda x: -x[1])),
        "top_periods": dict(sorted(periods.items(), key=lambda x: -x[1])),
    }
