from __future__ import annotations

import asyncpg
import os
import time
from datetime import date
from typing import Optional

_pool: Optional[asyncpg.Pool] = None
_max_date_cache: Optional[date] = None
_max_date_ts: float = 0.0
_MAX_DATE_TTL = 300.0  # re-fetch every 5 minutes


def _pg_dsn() -> str:
    return (
        f"postgresql://{os.getenv('PG_USER', 'dealer_user')}"
        f":{os.getenv('PG_PASSWORD', 'ChangeMe123!')}"
        f"@{os.getenv('PG_HOST', '203.0.113.10')}"
        f":{os.getenv('PG_PORT', '5434')}"
        f"/{os.getenv('PG_DB', 'dealer_api')}"
    )


async def init_pool() -> None:
    global _pool
    if _pool is not None:
        return
    _pool = await asyncpg.create_pool(
        dsn=_pg_dsn(),
        min_size=2,
        max_size=20,
        command_timeout=30,
        max_inactive_connection_lifetime=300,
        statement_cache_size=100,
        timeout=15,
        ssl="disable",
    )


async def get_pool() -> asyncpg.Pool:
    if _pool is None:
        await init_pool()
    return _pool  # type: ignore[return-value]


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


async def get_max_invoice_date() -> date:
    global _max_date_cache, _max_date_ts
    now = time.monotonic()
    if _max_date_cache is not None and now - _max_date_ts < _MAX_DATE_TTL:
        return _max_date_cache
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT MAX(invoice_date) FROM dealer_day_channel")
    max_d = row[0] if row else None
    if max_d is None:
        max_d = date.today()
    _max_date_cache = max_d
    _max_date_ts = now
    return _max_date_cache


# Table name constants (replaces VIEW_* / PROCESSED_* constants in api.py)
T_BASE = "dealer_day_baseproduct"
T_CAT  = "dealer_day_category"
T_CH   = "dealer_day_channel"
T_SB   = "dealer_day_subbrand"
