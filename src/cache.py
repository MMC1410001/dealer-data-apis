from __future__ import annotations

"""
Redis cache-aside layer.

Key format:  {version}:dealer:{endpoint}:{dealer_id}:{params}
Version:     stored in Redis key "dealer_api:cache_version"; fallback = today's date.
TTL:         26h (safety net if 9am job fails to bump version).

Circuit breaker: after CB_THRESHOLD consecutive Redis errors, skip Redis for
CB_TIMEOUT seconds, then retry.  Requests go straight to Postgres during
the open circuit.

Single-flight: for each cache key, only one coroutine runs the Postgres fetch;
every other caller awaits the same future and receives the same result.

Hit/miss counts are recorded in-process by mark_cache() and flushed to Redis by
the next analytics pipeline, so caching costs no extra Redis round-trips.
"""

import asyncio
import json
import logging
import os
import time
from datetime import date
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

import redis.asyncio as aioredis

# analytics has no module-level src imports, so this cannot cycle back into cache.
from src.analytics import mark_cache

log = logging.getLogger(__name__)

CACHE_TTL = int(os.getenv("REDIS_CACHE_TTL_SECONDS", str(26 * 3600)))

# ── circuit breaker ──────────────────────────────────────────────────────────
CB_THRESHOLD = 5
CB_TIMEOUT   = 30.0

_cb_failures  = 0
_cb_open_until = 0.0


def _cb_is_open() -> bool:
    return time.monotonic() < _cb_open_until


def _cb_ok() -> None:
    global _cb_failures
    _cb_failures = 0


def _cb_fail() -> None:
    global _cb_failures, _cb_open_until
    _cb_failures += 1
    if _cb_failures >= CB_THRESHOLD:
        _cb_open_until = time.monotonic() + CB_TIMEOUT
        _cb_failures = 0
        log.warning("Redis circuit breaker OPEN for %ds", CB_TIMEOUT)


# ── redis client (lazy init) ─────────────────────────────────────────────────
_redis: Optional[aioredis.Redis] = None


def _get_redis() -> aioredis.Redis:
    global _redis
    if _redis is None:
        host = os.getenv("REDIS_HOST", "dev-dealer-api-redis")
        port = int(os.getenv("REDIS_PORT", "6379"))
        _redis = aioredis.Redis(
            host=host,
            port=port,
            db=0,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
        )
    return _redis


async def close_redis() -> None:
    global _redis
    if _redis is not None:
        await _redis.aclose()
        _redis = None


# ── version (bumped by 9am refresh job) ──────────────────────────────────────
_version_cache: Optional[str] = None
_version_ts: float = 0.0
_VERSION_REFRESH = 60.0  # re-read version key every 60s


async def get_version() -> str:
    global _version_cache, _version_ts
    now = time.monotonic()
    if _version_cache is not None and now - _version_ts < _VERSION_REFRESH:
        return _version_cache
    try:
        if not _cb_is_open():
            v = await _get_redis().get("dealer_api:cache_version")
            if v:
                _cb_ok()
                _version_cache = v
                _version_ts = now
                return _version_cache
    except Exception:
        _cb_fail()
    # Fallback: today's date keeps TTL-based expiry working without bumping
    _version_cache = date.today().strftime("%Y%m%d")
    _version_ts = now
    return _version_cache


async def bump_version(new_version: Optional[str] = None) -> str:
    """Call from the 9am refresh job after Postgres is loaded."""
    v = new_version or date.today().strftime("%Y%m%d")
    try:
        await _get_redis().set("dealer_api:cache_version", v)
        log.info("Cache version bumped to %s", v)
    except Exception as exc:
        log.error("Failed to bump cache version: %s", exc)
    global _version_cache, _version_ts
    _version_cache = v
    _version_ts = time.monotonic()
    return v


# ── primitive get / set ───────────────────────────────────────────────────────
async def cache_get(key: str) -> Optional[str]:
    if _cb_is_open():
        return None
    try:
        val = await _get_redis().get(key)
        _cb_ok()
        return val
    except Exception as exc:
        log.debug("Redis GET error: %s", exc)
        _cb_fail()
        return None


async def cache_set(key: str, value: str, ttl: int = CACHE_TTL) -> None:
    if _cb_is_open():
        return
    try:
        await _get_redis().setex(key, ttl, value)
        _cb_ok()
    except Exception as exc:
        log.debug("Redis SET error: %s", exc)
        _cb_fail()


# ── single-flight ─────────────────────────────────────────────────────────────
# One asyncio.Future per in-flight key. A Future can be awaited by any number of
# waiters and hands the same result to all of them, and the entry is dropped in
# `finally` whether or not a waiter ever showed up — so nothing accumulates
# across requests.
_inflight_lock = asyncio.Lock()
_inflight: Dict[str, "asyncio.Future[Any]"] = {}


def _mark_retrieved(fut: "asyncio.Future[Any]") -> None:
    """Consume a failed future's exception so asyncio does not log it.

    The leader re-raises to its own caller regardless; without this, a failing
    fetch with no waiters emits "Future exception was never retrieved".
    """
    if not fut.cancelled():
        fut.exception()


async def get_or_compute(
    key: str,
    fetch: Callable[[], Awaitable[Any]],
    ttl: int = CACHE_TTL,
) -> Any:
    """
    Cache-aside with single-flight stampede protection.

    1. Check Redis.
    2. On miss, the first caller runs fetch(); every other caller awaits the
       same future.
    3. The winner writes to Redis; all waiters receive the same value.
    """
    raw = await cache_get(key)
    if raw is not None:
        mark_cache(True)
        return json.loads(raw)

    async with _inflight_lock:
        raw = await cache_get(key)
        if raw is not None:
            mark_cache(True)
            return json.loads(raw)

        fut = _inflight.get(key)
        leader = fut is None
        if leader:
            fut = asyncio.get_running_loop().create_future()
            fut.add_done_callback(_mark_retrieved)
            _inflight[key] = fut

    if not leader:
        # shield(): a waiter that gets cancelled (client disconnect, request
        # timeout) must not cancel the shared future out from under the leader
        # and every other waiter.
        return await asyncio.shield(fut)

    mark_cache(False)
    try:
        result = await fetch()
    except asyncio.CancelledError:
        if not fut.done():
            fut.cancel()
        raise
    except BaseException as exc:
        if not fut.done():
            fut.set_exception(exc)
        raise
    else:
        await cache_set(key, json.dumps(result), ttl)
        if not fut.done():
            fut.set_result(result)
        return result
    finally:
        async with _inflight_lock:
            if _inflight.get(key) is fut:
                del _inflight[key]


async def make_key(*parts: Any) -> str:
    """Build a versioned cache key."""
    version = await get_version()
    return version + ":" + "|".join(str(p) for p in parts)
