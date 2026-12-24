"""GET-only endpoints over precomputed cart recommendations (/cart-recs/...).

Auth: the app-wide x-api-key middleware. Every route catches its own errors and answers
404 (unknown id) or 503 (store unavailable); it never raises a 500.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Awaitable, Callable

from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response

from src.cart_recs import cache, queries
from src.cart_recs.queries import StoreUnavailable

log = logging.getLogger("cart_recs")
router = APIRouter(prefix="/cart-recs", tags=["cart-recs"])
_ID = re.compile(r"^[A-Za-z0-9_-]{1,20}$")


def _json(body: str, status: int = 200) -> Response:
    return Response(content=body, status_code=status, media_type="application/json")


def _err(status: int, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": detail})


async def _cached(kind: str, ident: str, compute: Callable[[], Awaitable[Any]], missing: str) -> Response:
    """Cache-aside under the current cartrec:version. A None result is a 404 and is not cached."""
    try:
        version = await cache.current_version()
        k = cache.key(version, kind, ident) if version else None
        if k:
            hit = await cache.get(k)
            if hit is not None:
                return _json(hit)
        data = await compute()
        if data is None:
            return _err(404, missing)
        body = json.dumps(data, separators=(",", ":"), default=str)
        if k:
            await cache.set(k, body)
        return _json(body)
    except Exception as e:  # noqa: BLE001 — never surface a 500
        log.exception("cart-recs %s %s failed: %s", kind, ident, e)
        return _err(503, "cart recommendations temporarily unavailable")


@router.get("/dealers/{dealer_id}/recommendations")
async def dealer_recommendations(dealer_id: str, channel: str = "11"):
    """Sections scheme / frequent / near_you for the dealer's distribution channel (10, 11, 21 share one set;
    12 = institutional, its own set with no scheme section), plus scheme progress the app uses to update
    "add n -> get Rs X extra CN" messages as the cart changes."""
    dealer_id = dealer_id.strip()
    group = queries.CHANNEL_GROUP.get(str(channel).strip())
    if group is None:
        return _err(404, "unknown distribution channel (use 10, 11, 12 or 21)")
    if not _ID.match(dealer_id):
        return _err(404, "no recommendations for dealer")
    return await _cached(f"dealer:{group}", dealer_id,
                         lambda: queries.dealer_recs(dealer_id, group), "no recommendations for dealer")


@router.get("/products/{product_code}/skus")
async def product_skus(product_code: str):
    product_code = product_code.strip()
    if not _ID.match(product_code):
        return _err(404, "unknown product")

    async def compute():
        rows = await queries.product_skus(product_code)
        return {"product_code": product_code, "skus": rows} if rows else None
    return await _cached("product", product_code, compute, "unknown product")


@router.get("/schemes")
async def schemes():
    async def compute():
        return {"schemes": await queries.schemes()}
    return await _cached("schemes", "all", compute, "no schemes")


@router.get("/catalog")
async def catalog(channel: str = "11"):
    """Pickable SKUs for the channel group (10/11/21: ~2k SKUs; 12: ~8.7k, mostly tinted colours), compact rows.
    Fetch once per cartrec version."""
    group = queries.CHANNEL_GROUP.get(str(channel).strip())
    if group is None:
        return _err(404, "unknown distribution channel (use 10, 11, 12 or 21)")

    async def compute():
        return {"channel_group": group, "cols": queries.CATALOG_COLS, "rows": await queries.catalog(group)}
    return await _cached("catalog", group, compute, "no catalog")


@router.get("/model")
async def model():
    """Ranking parameters (reach curve, weights) for client-side re-ranking."""
    return await _cached("model", "params", queries.model_params, "no model loaded")


@router.get("/meta")
async def meta():
    try:
        m = await queries.meta()
        return _err(404, "no load yet") if m is None else JSONResponse(content=m)
    except Exception as e:  # noqa: BLE001
        log.exception("cart-recs meta failed: %s", e)
        return _err(503, "cart recommendations temporarily unavailable")
