# tests/conftest.py
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path
from typing import Any, List, Optional

import pytest
from fastapi.testclient import TestClient

# -------------------------------------------------------------------
# 1) Ensure project root is on PYTHONPATH so "import src.api" works
# -------------------------------------------------------------------
ROOT = Path(__file__).resolve().parents[1]  # .../dealer_apis
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# -------------------------------------------------------------------
# 2) Load .env for API_MODULE_PATH, DEALER_API_KEY (pytest doesn't auto)
# -------------------------------------------------------------------
try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except Exception:
    pass

API_MODULE_PATH = os.getenv("API_MODULE_PATH", "src.api")


# -------------------------------------------------------------------
# DuckDB stub
# -------------------------------------------------------------------
class _FakeCursor:
    def __init__(self, rows=None, one=None):
        self._rows = rows or []
        self._one = one

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._one


def _from_dataset(ql: str, name: str) -> bool:
    """Match SQL that reads a processed parquet table (view or read_parquet path)."""
    view_map = {
        "baseproduct": "v_processed_base",
        "category": "v_processed_cat",
        "channel": "v_processed_ch",
        "subbrand": "v_processed_sb",
    }
    view = view_map[name]
    return view in ql or (f"dealer_day_{name}" in ql and "read_parquet" in ql)


class FakeDuckDBCon:
    """
    Stub DuckDB connection returning deterministic data depending on SQL.

    Key idea:
    - Match "stable signatures" for each endpoint query type.
    - Put more-specific matchers BEFORE generic "group by 1" matchers.
    - Support edge-case dealers:
        - MISSING: not found (exists check returns None)
        - EMPTY: exists but returns empty rows for aggregations
        - NODATA: exists but valid filters query returns (None,None,None)
    """

    def __init__(self):
        self.closed = False

    def execute(self, q: str, params: Optional[list] = None):
        ql = (q or "").lower()
        params = params or []

        # ----------------------------
        # dataset max invoice_date
        # ----------------------------
        if "select max(invoice_date)" in ql and _from_dataset(ql, "channel"):
            return _FakeCursor(one=("2026-01-19",))

        # ----------------------------
        # dealer exists check
        # ----------------------------
        if _from_dataset(ql, "baseproduct") and "where dealer_id = ?" in ql and "limit 1" in ql:
            dealer = str(params[0])
            if dealer == "MISSING":
                return _FakeCursor(one=None)
            # EMPTY + NODATA are "real" dealers for tests
            return _FakeCursor(one=(1,))

        # Convenience: "EMPTY" dealer returns no rows for almost everything
        is_empty_dealer = (len(params) > 0 and str(params[0]) == "EMPTY")

        # ----------------------------
        # overall-summary (optimized): daily totals (date,value,volume)
        # ----------------------------
        if (
            "cast(invoice_date as date) as invoice_date" in ql
            and _from_dataset(ql, "channel")
            and "group by 1" in ql
            and "sum(coalesce" in ql
            and "as value" in ql
            and "as volume" in ql
        ):
            from datetime import date
            if is_empty_dealer:
                return _FakeCursor(rows=[])

            # Channel filter simulation
            ch11_only = "in ('11')" in ql

            # Provide sparse daily points that, after bucketization in Python,
            # reproduce the legacy bucket-level stub expectations.
            # - MTD: Jan 1-19 2026
            #   - 1st-7th bucket total ~ 99,999 value, 999 vol
            #   - 8th-14th bucket total ~ 1,00,000 value, 1,000 vol  => formats to 1L and 1 KLtrs top
            # - YTD: ensure Q2 has non-zero so zero-fill behavior can be asserted
            if ch11_only:
                # Make MTD bigger when filtered
                rows = [
                    (date(2026, 1, 3), 150000.0, 900.0),
                    (date(2026, 1, 10), 2500000.0, 1200.0),
                    (date(2025, 7, 15), 2500000.0, 1200.0),  # Q2 (FY) non-zero
                ]
            else:
                rows = [
                    (date(2026, 1, 3), 99999.0, 999.0),
                    (date(2026, 1, 10), 100000.0, 1000.0),
                    (date(2025, 7, 15), 100000.0, 1000.0),  # Q2 (FY) non-zero
                ]
            return _FakeCursor(rows=rows)

        # ----------------------------
        # top-products (optimized): single scan returning product + many sums
        # Returns 2 + (5 filters × 4 metrics) = 22 columns.
        # ----------------------------
        if (
            _from_dataset(ql, "baseproduct")
            and "max(coalesce(baseproduct_name" in ql
            and ql.count("sum(case when invoice_date between") >= 10
            and "group by 1" in ql
        ):
            if is_empty_dealer:
                return _FakeCursor(rows=[])

            # Always return 3 products; values chosen so axis scaling tests pass
            def _row(code: str, name: str, cur_v: float, prev_v: float, cur_vol: float, prev_vol: float):
                out = [code, name]
                for _ in range(5):  # for each FILTER
                    out.extend([cur_v, prev_v, cur_vol, prev_vol])
                return tuple(out)

            rows = [
                _row("P1", "PROD 1", 2000.0, 8000.0, 25.0, 100.0),
                _row("P2", "PROD 2", 1000.0, 7000.0, 20.0, 90.0),
                _row("P3", "PROD 3", 500.0, 6000.0, 10.0, 80.0),
            ]
            return _FakeCursor(rows=rows)

        # ----------------------------
        # category-breakdown (optimized): category+subcategory + many sums
        # Returns 2 + (5 filters × 2 metrics) = 12 columns.
        # ----------------------------
        if (
            _from_dataset(ql, "category")
            and "as category" in ql
            and "as sub_category" in ql
            and ql.count("sum(case when invoice_date between") >= 5
            and "group by 1,2" in ql
        ):
            if is_empty_dealer:
                return _FakeCursor(rows=[])

            def _row(cat: str, sub: str, v: float, vol: float):
                out = [cat, sub]
                for _ in range(5):
                    out.extend([v, vol])
                return tuple(out)

            rows = [
                _row("Exterior", "Ext - Premium", 150000.0, 900.0),
                _row("Exterior", "Ext - Economy", 50000.0, 600.0),
                _row("Interior", "Int - Premium", 50000.0, 400.0),
            ]
            return _FakeCursor(rows=rows)

        # ----------------------------
        # channel-split (optimized): channel_id + many sums
        # Returns 1 + (5 filters × 2 metrics) = 11 columns.
        # ----------------------------
        if (
            _from_dataset(ql, "channel")
            and "select" in ql
            and "channel_id" in ql
            and ql.count("sum(case when invoice_date between") >= 5
            and "group by 1" in ql
        ):
            if is_empty_dealer:
                return _FakeCursor(rows=[])

            def _row(ch: str, v: float, vol: float):
                out = [ch]
                for _ in range(5):
                    out.extend([v, vol])
                return tuple(out)

            rows = [
                _row("11", 100000.0, 1000.0),
                _row("12", 99999.0, 999.0),
            ]
            return _FakeCursor(rows=rows)

        # ----------------------------
        # subbrand-split (optimized): code+name + many sums
        # Returns 2 + (5 filters × 2 metrics) = 12 columns.
        # ----------------------------
        if (
            _from_dataset(ql, "subbrand")
            and "subbrand_name" in ql
            and ql.count("sum(case when invoice_date between") >= 5
            and "group by 1,2" in ql
        ):
            if is_empty_dealer:
                return _FakeCursor(rows=[])

            def _row(code: str, name, v: float, vol: float):
                out = [code, name]
                for _ in range(5):
                    out.extend([v, vol])
                return tuple(out)

            rows = [
                _row("S1", "One", 100000.0, 900.0),
                _row("S2", "", 50000.0, 200.0),
                _row("S3", None, 25000.0, 100.0),
            ]
            return _FakeCursor(rows=rows)

        # ----------------------------
        # products/search main report rows (joined output)
        # MUST return 12 columns
        # Put this early to avoid collisions with generic GROUP BY patterns.
        # ----------------------------
        if (
            "with cur as" in ql
            and "joined as" in ql
            and "from joined" in ql
            and "growth_pct" in ql
            and "prev_value" in ql
            and "prev_volume" in ql
            and "cur_value" in ql
            and "cur_volume" in ql
            and "select" in ql
            and "order by" in ql
        ):
            if is_empty_dealer:
                return _FakeCursor(rows=[])

            # Simulate sort changing order
            if "order by growth_pct asc" in ql:
                rows = [
                    ("P2", "PROD 2", "C2", "Interior", "SB2", "Others", "12", 500.0, 50.0, 0.0, 0.0, 100.0),
                    ("P1", "PROD 1", "C1", "Exterior", "SB1", "One", "11", 1000.0, 100.0, 800.0, 90.0, 25.0),
                ]
            else:
                # default / desc
                rows = [
                    ("P1", "PROD 1", "C1", "Exterior", "SB1", "One", "11", 1000.0, 100.0, 800.0, 90.0, 25.0),
                    ("P2", "PROD 2", "C2", "Interior", "SB2", "Others", "12", 500.0, 50.0, 0.0, 0.0, 100.0),
                ]
            return _FakeCursor(rows=rows)

        # ----------------------------
        # products/search totals
        # ----------------------------
        if "as total_value" in ql and "as total_volume" in ql and _from_dataset(ql, "baseproduct"):
            if is_empty_dealer:
                return _FakeCursor(one=(0.0, 0.0))
            return _FakeCursor(one=(55555.0, 777.0))

        # ----------------------------
        # products/search valid filter values arrays
        # NODATA branch: return (None,None,None)
        # ----------------------------
        if "array_agg" in ql and "as categories" in ql and "as subbrands" in ql and "as channels" in ql:
            dealer = str(params[0]) if params else ""
            if dealer == "NODATA":
                return _FakeCursor(one=(None, None, None))
            if dealer == "CH11ONLY":
                return _FakeCursor(one=(["Exterior", "Interior"], ["One", "Others"], ["11"]))
            if is_empty_dealer:
                return _FakeCursor(one=([], [], []))
            return _FakeCursor(one=(["Exterior", "Interior"], ["One", "Others"], ["11", "12"]))

        # ----------------------------
        # products/search universe count
        # ----------------------------
        if "select count(*) from universe" in ql:
            if is_empty_dealer:
                return _FakeCursor(one=(0,))
            return _FakeCursor(one=(10,))

        # ----------------------------
        # overall-summary bucket sums
        # Detect which bucket logic is used by SQL signature
        # ----------------------------
        if "as x_bucket" in ql and "group by 1" in ql and "sum(vol)" in ql and "sum(v)" in ql:
            if is_empty_dealer:
                return _FakeCursor(rows=[])

            # Channel filter simulation
            ch11_only = "in ('11')" in ql

            # YTD: quarter labels exist in the SQL
            if "then 'q1'" in ql and "then 'q2'" in ql and "then 'q3'" in ql:
                # Return ONLY Q2 so API must zero-fill others
                if ch11_only:
                    rows = [("Q2", 2500000.0, 1200.0)]
                else:
                    rows = [("Q2", 100000.0, 1000.0)]
                return _FakeCursor(rows=rows)

            # QTD / PREVIOUS QUARTER: month labels (strftime '%b')
            if "strftime" in ql and "%b" in ql:
                rows = [("Jan", 99999.0, 999.0), ("Feb", 100000.0, 1000.0)]
                return _FakeCursor(rows=rows)

            # MTD/PREV MONTH: day buckets
            if ch11_only:
                rows = [
                    ("1st-7th", 150000.0, 900.0),
                    ("8th-14th", 2500000.0, 1200.0),
                ]
            else:
                rows = [
                    ("1st-7th", 99999.0, 999.0),      # boundary
                    ("8th-14th", 100000.0, 1000.0),   # boundary -> 1L, 1 KLtrs
                ]
            return _FakeCursor(rows=rows)

        # ----------------------------
        # top-products ranked list (code, name, value_total)
        # ----------------------------
        if "order by value_total desc" in ql and "value_total" in ql and "limit" in ql:
            if is_empty_dealer:
                return _FakeCursor(rows=[])
            return _FakeCursor(rows=[("P1", "PROD 1", 1000.0), ("P2", "PROD 2", 900.0), ("P3", "PROD 3", 800.0)])

        # top-products metrics fetch by ids:
        # returns (productCode, value_sum, volume_sum)
        if "productcode" in ql and "in (" in ql and "value_sum" in ql and "volume_sum" in ql and "group by 1" in ql:
            if is_empty_dealer:
                return _FakeCursor(rows=[])

            start = str(params[1]) if len(params) > 1 else ""
            # if prev window year is 2025 -> huge
            if start.startswith("2025"):
                rows = [("P1", 8000.0, 100.0), ("P2", 7000.0, 90.0), ("P3", 6000.0, 80.0)]
            else:
                rows = [("P1", 2000.0, 25.0), ("P2", 1000.0, 20.0), ("P3", 500.0, 10.0)]
            return _FakeCursor(rows=rows)

        # ----------------------------
        # category-breakdown: category sums (3 cols)
        # Make it specific to avoid matching products/search.
        # ----------------------------
        if (
            "as category" in ql
            and "sum(coalesce" in ql
            and _from_dataset(ql, "category")
            and "group by 1" in ql
            and "subcategory_name" not in ql
            and "with cur as" not in ql
            and "joined as" not in ql
        ):
            if is_empty_dealer:
                return _FakeCursor(rows=[])
            rows = [("Exterior", 200000.0, 1500.0), ("Interior", 50000.0, 400.0)]
            return _FakeCursor(rows=rows)

        # category-breakdown: subcategory split (4 cols)
        if "subcategory_name" in ql and "group by 1,2" in ql:
            if is_empty_dealer:
                return _FakeCursor(rows=[])
            rows = [
                ("Exterior", "Ext - Premium", 150000.0, 900.0),
                ("Exterior", "Ext - Economy", 50000.0, 600.0),
                ("Interior", "Int - Premium", 50000.0, 400.0),
            ]
            return _FakeCursor(rows=rows)

        # ----------------------------
        # channel-split (3 cols)
        # ----------------------------
        if "channel_id" in ql and "group by 1" in ql and "value_sum" in ql and "volume_sum" in ql and _from_dataset(ql, "channel"):
            if is_empty_dealer:
                return _FakeCursor(rows=[])
            rows = [("11", 100000.0, 1000.0), ("12", 99999.0, 999.0)]
            return _FakeCursor(rows=rows)

        # ----------------------------
        # subbrand-split (4 cols)
        # include blank + null -> should normalize to Others in API SQL
        # ----------------------------
        if "subbrand_name" in ql and "group by 1,2" in ql and _from_dataset(ql, "subbrand"):
            if is_empty_dealer:
                return _FakeCursor(rows=[])
            rows = [
                ("S1", "One", 100000.0, 900.0),
                ("S2", "", 50000.0, 200.0),
                ("S3", None, 25000.0, 100.0),
            ]
            return _FakeCursor(rows=rows)

        # ----------------------------
        # sales/analytics: single query with many SUM(CASE...) aggregates
        # ----------------------------
        if ql.count("sum(case when invoice_date between") >= 10 and "where dealer_id = ?" in ql:
            if is_empty_dealer:
                return _FakeCursor(one=tuple([0.0] * 20))
            return _FakeCursor(one=tuple([123456.0] * 20))

        # Fallback
        return _FakeCursor(rows=[], one=(0,))

    def close(self):
        self.closed = True


# -------------------------------------------------------------------
# Fixtures
# -------------------------------------------------------------------
@pytest.fixture(scope="session")
def api_module():
    mod = importlib.import_module(API_MODULE_PATH)
    return mod


@pytest.fixture(autouse=True)
def _patch_db_and_clear_cache(api_module, monkeypatch):
    """
    Always:
    - patch api_module._duckdb_query to yield FakeDuckDBCon
    - clear dataset max date cache so asOfDate tests are deterministic
    - default to auth bypass unless a test explicitly enables it
    """
    from contextlib import contextmanager

    @contextmanager
    def _fake_duckdb_query():
        yield FakeDuckDBCon()

    monkeypatch.setattr(api_module, "_duckdb_query", _fake_duckdb_query)
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "0")

    # clear cached max date between tests so auth/asof behaviors are stable
    if hasattr(api_module, "_dataset_max_invoice_date"):
        try:
            api_module._dataset_max_invoice_date.cache_clear()
        except Exception:
            pass
    if hasattr(api_module, "_reset_runtime_caches"):
        try:
            api_module._reset_runtime_caches()
        except Exception:
            pass

    # default: bypass auth unless test changes this
    if hasattr(api_module, "DEALER_API_KEY"):
        api_module.DEALER_API_KEY = ""


@pytest.fixture()
def client(api_module):
    app = getattr(api_module, "app")
    return TestClient(app)


@pytest.fixture()
def client_auth_enabled(api_module):
    """
    Returns (client_no_key, client_with_key, secret) for auth tests.
    """
    app = getattr(api_module, "app")
    secret = "test-secret"
    api_module.DEALER_API_KEY = secret

    c_no = TestClient(app)
    c_yes = TestClient(app, headers={"x-api-key": secret})
    return c_no, c_yes, secret