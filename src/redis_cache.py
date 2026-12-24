from __future__ import annotations

import json
from typing import Any, List, Optional, Tuple

import redis.asyncio as aioredis

from src.config import REDIS_CACHE_TTL_SECONDS, REDIS_URL
from src.metrics import REDIS_ERRORS, REDIS_HITS, REDIS_MISSES

_redis: Optional[aioredis.Redis] = None


def get_redis() -> aioredis.Redis:
    global _redis
    if _redis is None:
        pool = aioredis.ConnectionPool.from_url(
            REDIS_URL, max_connections=200, decode_responses=True
        )
        _redis = aioredis.Redis(connection_pool=pool)
    return _redis


async def cache_get(key: str) -> Optional[str]:
    try:
        val = await get_redis().get(key)
        if val:
            REDIS_HITS.inc()
        else:
            REDIS_MISSES.inc()
        return val
    except Exception:
        REDIS_ERRORS.inc()
        return None


async def cache_set(key: str, value: str, ttl: int = REDIS_CACHE_TTL_SECONDS) -> None:
    try:
        await get_redis().set(key, value, ex=ttl)
    except Exception:
        REDIS_ERRORS.inc()


async def pipeline_warm(
    entries: List[Tuple[str, str]], ttl: int = REDIS_CACHE_TTL_SECONDS
) -> None:
    """Batch-write (key, json_str) pairs via pipeline. Used after data refresh."""
    try:
        pipe = get_redis().pipeline(transaction=False)
        for k, v in entries:
            pipe.set(k, v, ex=ttl)
        await pipe.execute()
    except Exception:
        REDIS_ERRORS.inc()


async def close_redis() -> None:
    global _redis
    if _redis is not None:
        await _redis.aclose()
        _redis = None


def cache_key(*parts: Any) -> str:
    return "|".join(str(p) for p in parts)
