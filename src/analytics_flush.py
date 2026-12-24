"""
analytics_flush.py — nightly background task: Redis analytics → Postgres.

Wakes at ANALYTICS_FLUSH_HOUR (default 2 AM), reads the past
ANALYTICS_FLUSH_LOOKBACK_DAYS of Redis daily hashes, and upserts into
three Postgres tables. Tables are created automatically on first run.

Redis data is NOT deleted after flush — it expires via its own 30-day TTL.
All Postgres writes are idempotent (ON CONFLICT DO UPDATE), so the task can
safely re-run if the previous night's run failed.

Postgres tables created
───────────────────────
api_analytics_daily    — per endpoint per day: calls, timing, errors
                         endpoint='__total__' row holds day-level cache stats
api_analytics_filters  — filter param usage per day (channel, period)
api_analytics_dealers  — top dealer traffic per day
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import date, datetime, timedelta
from typing import List, Tuple

log = logging.getLogger(__name__)

FLUSH_HOUR = int(os.getenv("ANALYTICS_FLUSH_HOUR", "2"))
LOOKBACK_DAYS = int(os.getenv("ANALYTICS_FLUSH_LOOKBACK_DAYS", "7"))

_KNOWN_ENDPOINTS = [
    "overall_summary", "top_products", "category_breakdown",
    "channel_split", "subbrand_split", "analytics", "product_search",
    "health", "other",
]

_DDL = """
CREATE TABLE IF NOT EXISTS api_analytics_daily (
    date         DATE        NOT NULL,
    endpoint     VARCHAR(64) NOT NULL,
    total_calls  BIGINT      NOT NULL DEFAULT 0,
    ms_sum       BIGINT      NOT NULL DEFAULT 0,
    slow_2s      INT         NOT NULL DEFAULT 0,
    slow_10s     INT         NOT NULL DEFAULT 0,
    err_4xx      INT         NOT NULL DEFAULT 0,
    err_5xx      INT         NOT NULL DEFAULT 0,
    cache_hits   BIGINT      NOT NULL DEFAULT 0,
    cache_misses BIGINT      NOT NULL DEFAULT 0,
    PRIMARY KEY (date, endpoint)
);

CREATE TABLE IF NOT EXISTS api_analytics_filters (
    date         DATE         NOT NULL,
    filter_type  VARCHAR(32)  NOT NULL,
    filter_value VARCHAR(128) NOT NULL,
    call_count   BIGINT       NOT NULL DEFAULT 0,
    PRIMARY KEY (date, filter_type, filter_value)
);

CREATE TABLE IF NOT EXISTS api_analytics_dealers (
    date         DATE        NOT NULL,
    dealer_id    VARCHAR(64) NOT NULL,
    call_count   BIGINT      NOT NULL DEFAULT 0,
    PRIMARY KEY (date, dealer_id)
);
"""


def _pg_dsn() -> str:
    user = os.getenv("PG_USER", "dealer_user")
    password = os.getenv("PG_PASSWORD", "")
    host = os.getenv("PG_HOST", "localhost")
    port = os.getenv("PG_PORT", "5432")
    db = os.getenv("PG_DB", "dealer_api")
    return f"postgresql://{user}:{password}@{host}:{port}/{db}"


async def flush_to_postgres() -> None:
    """
    Read Redis analytics for the past LOOKBACK_DAYS and upsert to Postgres.
    Safe to call multiple times — all writes are idempotent.
    """
    from src.cache import _get_redis, _cb_is_open
    import asyncpg

    if _cb_is_open():
        log.warning("analytics_flush: Redis circuit breaker open, skipping")
        return

    r = _get_redis()
    today = date.today()
    target_dates = [today - timedelta(days=i) for i in range(LOOKBACK_DAYS)]

    # Read all days from Redis in a single pipeline
    try:
        pipe = r.pipeline(transaction=False)
        for d in target_dates:
            pipe.hgetall(f"analytics:day:{d.strftime('%Y%m%d')}")
        for d in target_dates:
            pipe.zrange(f"analytics:day:{d.strftime('%Y%m%d')}:dealers", 0, -1, withscores=True)
        results = await pipe.execute()
    except Exception as exc:
        log.error("analytics_flush: Redis read failed: %s", exc)
        return

    day_hashes = results[:len(target_dates)]
    day_dealers = results[len(target_dates):]

    # Build rows to upsert
    daily_rows: List[Tuple] = []
    filter_rows: List[Tuple] = []
    dealer_rows: List[Tuple] = []

    for i, d in enumerate(target_dates):
        raw = day_hashes[i] or {}
        if not raw:
            continue  # no data for this day

        cache_hits = int(raw.get("cache:hit", 0))
        cache_misses = int(raw.get("cache:miss", 0))
        total_calls = int(raw.get("req:total:count", 0))

        # One '__total__' row per day — captures day-level cache stats
        daily_rows.append((d, "__total__", total_calls, 0, 0, 0, 0, 0, cache_hits, cache_misses))

        # Per-endpoint rows
        for ep in _KNOWN_ENDPOINTS:
            count = int(raw.get(f"req:{ep}:count", 0))
            if count == 0:
                continue
            err_4xx = sum(int(v) for k, v in raw.items() if k.startswith(f"req:{ep}:err:4"))
            err_5xx = sum(int(v) for k, v in raw.items() if k.startswith(f"req:{ep}:err:5"))
            daily_rows.append((
                d,
                ep,
                count,
                int(raw.get(f"req:{ep}:ms_sum", 0)),
                int(raw.get(f"req:{ep}:slow_2s", 0)),
                int(raw.get(f"req:{ep}:slow_10s", 0)),
                err_4xx,
                err_5xx,
                0,  # cache stats only on __total__
                0,
            ))

        # Filter usage rows
        for k, v in raw.items():
            if k.startswith("filter:channel:"):
                filter_rows.append((d, "channel", k[len("filter:channel:"):], int(v)))
            elif k.startswith("filter:period:"):
                filter_rows.append((d, "period", k[len("filter:period:"):], int(v)))

        # Dealer traffic rows
        for dealer_id, score in (day_dealers[i] or []):
            dealer_rows.append((d, dealer_id, int(score)))

    if not daily_rows and not filter_rows and not dealer_rows:
        log.info("analytics_flush: no data to flush")
        return

    try:
        conn = await asyncpg.connect(_pg_dsn(), ssl="disable")
    except Exception as exc:
        log.error("analytics_flush: Postgres connect failed: %s", exc)
        return

    try:
        await conn.execute(_DDL)

        if daily_rows:
            await conn.executemany(
                """
                INSERT INTO api_analytics_daily
                    (date, endpoint, total_calls, ms_sum, slow_2s, slow_10s,
                     err_4xx, err_5xx, cache_hits, cache_misses)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
                ON CONFLICT (date, endpoint) DO UPDATE SET
                    total_calls  = EXCLUDED.total_calls,
                    ms_sum       = EXCLUDED.ms_sum,
                    slow_2s      = EXCLUDED.slow_2s,
                    slow_10s     = EXCLUDED.slow_10s,
                    err_4xx      = EXCLUDED.err_4xx,
                    err_5xx      = EXCLUDED.err_5xx,
                    cache_hits   = GREATEST(api_analytics_daily.cache_hits,  EXCLUDED.cache_hits),
                    cache_misses = GREATEST(api_analytics_daily.cache_misses, EXCLUDED.cache_misses)
                """,
                daily_rows,
            )

        if filter_rows:
            await conn.executemany(
                """
                INSERT INTO api_analytics_filters (date, filter_type, filter_value, call_count)
                VALUES ($1,$2,$3,$4)
                ON CONFLICT (date, filter_type, filter_value) DO UPDATE SET
                    call_count = EXCLUDED.call_count
                """,
                filter_rows,
            )

        if dealer_rows:
            await conn.executemany(
                """
                INSERT INTO api_analytics_dealers (date, dealer_id, call_count)
                VALUES ($1,$2,$3)
                ON CONFLICT (date, dealer_id) DO UPDATE SET
                    call_count = EXCLUDED.call_count
                """,
                dealer_rows,
            )

        log.info(
            "analytics_flush: done — %d endpoint rows, %d filter rows, %d dealer rows across %d days",
            len(daily_rows), len(filter_rows), len(dealer_rows), len(target_dates),
        )

    except Exception as exc:
        log.error("analytics_flush: Postgres write failed: %s", exc)
    finally:
        await conn.close()


async def run_flush_loop() -> None:
    """
    Background loop: sleep until ANALYTICS_FLUSH_HOUR, flush, repeat.
    Started as an asyncio task in the API lifespan.
    """
    while True:
        now = datetime.now()
        target = now.replace(hour=FLUSH_HOUR, minute=0, second=0, microsecond=0)
        if now >= target:
            target += timedelta(days=1)
        sleep_secs = (target - now).total_seconds()
        log.info(
            "analytics_flush: next run at %s (in %.0f min)",
            target.strftime("%Y-%m-%d %H:%M"),
            sleep_secs / 60,
        )
        await asyncio.sleep(sleep_secs)
        try:
            await flush_to_postgres()
        except Exception as exc:
            log.error("analytics_flush: unhandled error in flush: %s", exc)
