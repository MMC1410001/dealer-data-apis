"""Unit tests for /cart-recs routing and failure handling. No DB or Redis needed: queries and cache are faked.

python -m pytest tests/test_cart_recs.py -q
"""
import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.cart_recs import cache, queries, router as R


@pytest.fixture()
def client(monkeypatch):
    calls = {"recs": []}

    async def no_version():
        return None

    async def dealer_recs(dealer, group):
        calls["recs"].append((dealer, group))
        if dealer == "+91 90000 00000":
            return None
        return {"dealer_code": dealer, "channel_group": group, "sections": {"scheme": [], "frequent": [], "near_you": []},
                "schemes": []}

    async def catalog(group):
        return [["sku", "pc"]]

    monkeypatch.setattr(cache, "current_version", no_version)
    monkeypatch.setattr(queries, "dealer_recs", dealer_recs)
    monkeypatch.setattr(queries, "catalog", catalog)
    app = FastAPI()
    app.include_router(R.router)
    c = TestClient(app)
    c.calls = calls
    return c


@pytest.mark.parametrize("ch,group", [("10", "gen"), ("11", "gen"), ("21", "gen"), ("12", "c12")])
def test_channel_maps_to_group(client, ch, group):
    r = client.get(f"/cart-recs/dealers/+91 90000 00000/recommendations?channel={ch}")
    assert r.status_code == 200 and r.json()["channel_group"] == group


def test_default_channel_is_gen(client):
    assert client.get("/cart-recs/dealers/+91 90000 00000/recommendations").json()["channel_group"] == "gen"


@pytest.mark.parametrize("ch", ["7", "14", "x", ""])
def test_unknown_channel_404(client, ch):
    assert client.get(f"/cart-recs/dealers/+91 90000 00000/recommendations?channel={ch}").status_code == 404
    assert client.get(f"/cart-recs/catalog?channel={ch}").status_code == 404


def test_unknown_dealer_404(client):
    assert client.get("/cart-recs/dealers/+91 90000 00000/recommendations").status_code == 404


def test_bad_dealer_id_never_queries(client):
    r = client.get("/cart-recs/dealers/1'%20OR%201=1/recommendations")
    assert r.status_code == 404 and client.calls["recs"] == []


def test_store_unavailable_is_503(client, monkeypatch):
    async def down(*a, **k):
        raise queries.StoreUnavailable("down")
    monkeypatch.setattr(queries, "dealer_recs", down)
    assert client.get("/cart-recs/dealers/+91 90000 00000/recommendations").status_code == 503


def test_unexpected_error_is_503_not_500(client, monkeypatch):
    async def boom(*a, **k):
        raise ValueError("boom")
    monkeypatch.setattr(queries, "dealer_recs", boom)
    assert client.get("/cart-recs/dealers/+91 90000 00000/recommendations").status_code == 503


def test_db_breaker_fails_fast(monkeypatch):
    monkeypatch.setattr(queries, "_down_until", 10 ** 12)
    with pytest.raises(queries.StoreUnavailable):
        asyncio.run(queries.pool())


def test_cache_keys_are_prefixed():
    assert cache.key("3", "dealer:gen", "+91 90000 00000") == "cartrec:v3:s3:dealer:gen:+91 90000 00000"
