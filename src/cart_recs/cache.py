"""Redis helpers for cart-recs. Every key starts with `cartrec:` and has a TTL.

Keys: cartrec:version (own version; never the sales cache version)
      cartrec:v{version}:{kind}:{id}
Clearing is SCAN + DEL on the cartrec: prefix only; never FLUSHDB / FLUSHALL / KEYS.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

import redis.asyncio as aioredis

from src.cart_recs import config

log = logging.getLogger("cart_recs")
PREFIX = "cartrec:"
VERSION_KEY = PREFIX + "version"
SHAPE = "s3"   # bump when a response shape changes, so cached responses in the old shape are not served
_redis: Optional[aioredis.Redis] = None
_down_until = 0.0            # after a Redis error, skip Redis (no retry) until this monotonic time
BREAK_SECONDS = 30


def _up() -> bool:
    return time.monotonic() >= _down_until


def _trip(op: str, e: Exception) -> None:
    global _down_until
    _down_until = time.monotonic() + BREAK_SECONDS
    log.warning("cartrec %s failed, skipping Redis for %ss: %s", op, BREAK_SECONDS, e)


def get_redis() -> Optional[aioredis.Redis]:
    global _redis
    if not config.REDIS_URL or not _up():
        return None
    if _redis is None:
        _redis = aioredis.Redis.from_url(config.REDIS_URL, max_connections=50, decode_responses=True,
                                         socket_timeout=2, socket_connect_timeout=2)
    return _redis


_live: Optional[str] = None
_live_ts = 0.0
LIVE_CHECK_SECONDS = 60


async def current_version() -> Optional[str]:
    """The live load version, read from cart_recs.model at most once a minute per worker. Cache keys carry it, so a
    new load is picked up within a minute even if the loader could not reach Redis. If Postgres is unreachable, the
    cartrec:version key is used instead, so cached responses keep being served."""
    global _live, _live_ts
    now = time.monotonic()
    if _live is not None and now - _live_ts < LIVE_CHECK_SECONDS:
        return _live
    from src.cart_recs import queries  # local import: queries does not depend on cache
    try:
        v = await queries.live_version()
        _live, _live_ts = (str(v) if v is not None else None), now
        return _live
    except Exception as e:  # noqa: BLE001
        log.warning("cartrec live version read failed: %s", e)
    r = get_redis()
    if r is None:
        return _live
    try:
        return await r.get(VERSION_KEY) or _live
    except Exception as e:
        _trip("version read", e)
        return _live


def key(version: str, kind: str, ident: str) -> str:
    return f"{PREFIX}v{version}:{SHAPE}:{kind}:{ident}"


async def get(k: str) -> Optional[str]:
    r = get_redis()
    if r is None:
        return None
    try:
        return await r.get(k)
    except Exception as e:
        _trip("get", e)
        return None


async def set(k: str, value: str) -> None:  # noqa: A001
    r = get_redis()
    if r is None:
        return
    try:
        await r.set(k, value, ex=config.CACHE_TTL_SECONDS)
    except Exception as e:
        _trip("set", e)


async def close() -> None:
    global _redis
    if _redis is not None:
        await _redis.aclose()
        _redis = None
