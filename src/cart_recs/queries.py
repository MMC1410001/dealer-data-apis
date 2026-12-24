"""Read-only SQL against schema cart_recs, on its own asyncpg pool (cart_recs_user)."""
from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional

import asyncpg

from src.cart_recs import config

_pool: Optional[asyncpg.Pool] = None
_down_until = 0.0            # after a connection failure, fail fast (no retry) until this monotonic time
BREAK_SECONDS = 30
CONNECT_TIMEOUT = 3
SECTIONS = ("scheme", "frequent", "near_you")
CHANNEL_GROUP = {"10": "gen", "11": "gen", "21": "gen", "12": "c12"}   # app channel -> list set


async def _init(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


class StoreUnavailable(RuntimeError):
    pass


async def pool() -> asyncpg.Pool:
    global _pool, _down_until
    if time.monotonic() < _down_until:
        raise StoreUnavailable("cart_recs db marked down")
    if _pool is None:
        if not config.DATABASE_URL:
            raise StoreUnavailable("CART_RECS_DATABASE_URL is not set")
        try:
            _pool = await asyncpg.create_pool(dsn=config.DATABASE_URL, min_size=1, max_size=config.POOL_MAX,
                                              command_timeout=10, timeout=CONNECT_TIMEOUT, init=_init,
                                              server_settings={"search_path": config.SCHEMA,
                                                               "default_transaction_read_only": "on"})
        except Exception as e:
            _down_until = time.monotonic() + BREAK_SECONDS
            raise StoreUnavailable(f"cart_recs db connect failed: {e}") from e
    return _pool


@asynccontextmanager
async def _conn() -> AsyncIterator[asyncpg.Connection]:
    """A pooled connection; connection-level failures open the breaker for BREAK_SECONDS."""
    global _down_until
    p = await pool()
    try:
        async with p.acquire(timeout=CONNECT_TIMEOUT) as c:
            yield c
    except (OSError, asyncpg.exceptions.ConnectionDoesNotExistError,
            asyncpg.exceptions.CannotConnectNowError, asyncpg.exceptions.InterfaceError) as e:
        _down_until = time.monotonic() + BREAK_SECONDS
        raise StoreUnavailable(f"cart_recs db connection failed: {e}") from e


async def close() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


async def live_version() -> Optional[int]:
    async with _conn() as c:
        return await c.fetchval("SELECT max(version) FROM model")


async def meta() -> Optional[Dict[str, Any]]:
    async with _conn() as c:
        r = await c.fetchrow("SELECT version, as_of, build_date, loaded_at, rows FROM model ORDER BY version DESC LIMIT 1")
    if r is None:
        return None
    return {"version": r["version"], "as_of": r["as_of"], "build_date": r["build_date"],
            "loaded_at": r["loaded_at"].isoformat(), "rows": r["rows"]}


async def model_params() -> Optional[Dict[str, Any]]:
    async with _conn() as c:
        p = await c.fetchval("SELECT params FROM model ORDER BY version DESC LIMIT 1")
    if isinstance(p, dict):
        p.pop("feature_text", None)   # labels for explanation codes; the app has no explanations
    return p


async def dealer_recs(dealer_code: str, group: str) -> Optional[Dict[str, Any]]:
    """Only what the app needs to show and re-rank on device; scheme statics, SKU catalog and model
    parameters come from their own versioned calls (/schemes, /catalog, /model), fetched once a day."""
    async with _conn() as c:
        d = await c.fetchrow("SELECT dealer_code, territory FROM dealer WHERE dealer_code = $1 AND channel_group = $2",
                             dealer_code, group)
        if d is None:
            return None
        recs = await c.fetch(
            "SELECT section, rank, product_code, sku, name, vol_per_unit, days_90, base_score, scheme_ids, "
            "variants, blend_model, reason, due, days_since, cycle_days" +
            " FROM dealer_rec WHERE dealer_code = $1 AND channel_group = $2 ORDER BY section, rank", dealer_code, group)
        prog = await c.fetch(
            "SELECT scheme_id, days_left, basis_now, gsr_now, rs_per_unit, typical_month, eb_required_level "
            "FROM dealer_scheme WHERE dealer_code = $1 ORDER BY scheme_id", dealer_code) if group == "gen" else []
    out: Dict[str, Any] = {"dealer_code": d["dealer_code"], "channel_group": group, "territory": d["territory"],
                           "sections": {s: [] for s in SECTIONS}, "schemes": [dict(r) for r in prog]}
    for r in recs:
        item = {k: v for k, v in dict(r).items() if v is not None}   # section-specific fields only where set
        sec = item.pop("section")
        item["scheme_ids"] = list(item.get("scheme_ids") or [])
        v = item.get("variants")
        if isinstance(v, dict) and v.get("mine"):   # prices come from the app, not from us: [sku, days_bought] only
            item["variants"] = {**v, "mine": [m[:2] for m in v["mine"]]}
        out["sections"][sec].append(item)
    return out


async def catalog(group: str) -> List[List[Any]]:
    """Pickable SKUs of a channel group (sold to its dealers in 90 days), as compact rows (see CATALOG_COLS)."""
    col = "dealers_c12" if group == "c12" else "dealers"
    async with _conn() as c:
        rows = await c.fetch("SELECT " + ", ".join(CATALOG_COLS) + f" FROM catalog_sku WHERE {col} > 0 "
                             f"ORDER BY product_code, {col} DESC, sku")
    return [list(r) for r in rows]


CATALOG_COLS = ["sku", "product_code", "product_name", "shade_code", "shade_name", "pack", "vol_per_unit",
                "dealers", "colour_code", "dealers_c12"]


async def product_skus(product_code: str) -> List[Dict[str, Any]]:
    async with _conn() as c:
        rows = await c.fetch(
            "SELECT sku, product_code, product_name, shade_code, shade_name, pack, vol_per_unit, dealers, colour_code, dealers_c12 "
            "FROM catalog_sku WHERE product_code = $1 ORDER BY dealers DESC NULLS LAST, dealers_c12 DESC NULLS LAST, sku",
            product_code)
    return [dict(r) for r in rows]


async def schemes() -> List[Dict[str, Any]]:
    async with _conn() as c:
        rows = await c.fetch("SELECT scheme_id, component, label, type, basis, cal_type, per_qty, slabs FROM scheme ORDER BY scheme_id")
    return [dict(r) for r in rows]
