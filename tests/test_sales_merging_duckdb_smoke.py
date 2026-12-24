"""Smoke test for DuckDB merge path (no large sales.parquet required)."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pandas as pd

from src.sales_merging import (
    DEDUPE_KEYS,
    NEW_SALES_DIR,
    _merge_with_duckdb,
    drop_rows_missing_dealer_or_invoice_date,
    drop_sku999_zero_gsr_positive_vol_rows,
    prepare_sales_excel_batch,
    resolve_merged_excel_output_path,
)

KEYS = ("dealer_code", "invoice", "lineitem", "sku_no", "gsr", "final_sales_vol")


def test_drop_sku999_zero_gsr_positive_vol_rows() -> None:
    df = pd.DataFrame(
        {
            "sku_no": [
                "000000932002990999",
                "000000932002990990",
                "0000009320029900320",
            ],
            "gsr": ["0", "0", "100"],
            "final_sales_vol": ["20", "15", "10"],
        }
    )
    out = drop_sku999_zero_gsr_positive_vol_rows(df, label="test")
    assert len(out) == 1
    assert out.iloc[0]["sku_no"].endswith("320")


def test_resolve_merged_excel_output_path_adds_xlsx() -> None:
    p = resolve_merged_excel_output_path("May_merged")
    assert p == NEW_SALES_DIR / "May_merged.xlsx"


def test_prepare_sales_excel_batch_dedupes_normalized_keys() -> None:
    base = {k: "1" for k in DEDUPE_KEYS}
    base.update(
        {
            "dealer_code": "+91 90000 00000",
            "invoice": "1153956131",
            "lineitem": "100",
            "sku_no": "0000009320029900320",
            "gsr": "4810",
            "final_sales_vol": "20",
            "invoice_date": "2026-05-01",
        }
    )
    dup = dict(base)
    dup["invoice"] = "1153956131.0"
    dup["lineitem"] = "100.0"
    bad = dict(base)
    bad["dealer_code"] = ""
    bad["invoice_date"] = "2026-05-02"

    df = pd.DataFrame([base, dup, bad])
    out = prepare_sales_excel_batch(df, label="test")
    assert len(out) == 1
    assert out.iloc[0]["dealer_code"] == "+91 90000 00000"


def test_drop_rows_missing_dealer_or_invoice_date() -> None:
    df = pd.DataFrame(
        {
            "dealer_code": ["+91 90000 00000", "", None, "+91 90000 00000"],
            "invoice_date": ["2026-05-01", "2026-05-02", "2026-05-03", pd.NaT],
            "gsr": [100.0, 200.0, 300.0, 400.0],
        }
    )
    out = drop_rows_missing_dealer_or_invoice_date(df, label="test")
    assert len(out) == 1
    assert out.iloc[0]["dealer_code"] == "+91 90000 00000"


def test_duckdb_merge_dedupe_new_wins() -> None:
    d = {k: [1, 1, 2] for k in KEYS}
    d["qty"] = [10, 11, 20]
    d["sku"] = ["a", "a", "b"]
    old = pd.DataFrame(d)
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "old.parquet"
        old.to_parquet(p, index=False)
        new = pd.DataFrame({k: [1] for k in KEYS} | {"qty": [99], "sku": ["z"]})
        out = Path(td) / "out.parquet"
        _merge_with_duckdb(p, new, out, KEYS, "invoice_date", None, None)
        merged = pd.read_parquet(out)
    assert len(merged) == 2
    hit = merged[(merged["dealer_code"] == 1) & (merged["sku"] == "z")]
    assert len(hit) == 1 and int(hit["qty"].iloc[0]) == 99


def test_duckdb_merge_date_slice_on_existing() -> None:
    d = {k: [1, 1, 2] for k in KEYS}
    d["qty"] = [10, 11, 20]
    d["sku"] = ["a", "a", "b"]
    old = pd.DataFrame(d)
    old["invoice_date"] = pd.to_datetime(
        ["2024-01-01", "2024-01-02", "2024-01-03"]
    )
    new = pd.DataFrame({k: [3] for k in KEYS} | {"qty": [1], "sku": ["n"]})
    new["invoice_date"] = pd.to_datetime(["2025-01-01"])
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "old.parquet"
        old.to_parquet(p, index=False)
        out = Path(td) / "out.parquet"
        _merge_with_duckdb(
            p,
            new,
            out,
            KEYS,
            "invoice_date",
            pd.Timestamp("2024-01-02"),
            pd.Timestamp("2024-01-02"),
        )
        r = pd.read_parquet(out)
    # Middle date row excluded; other two old rows + new
    assert len(r) == 3


def test_duckdb_date_window_only_overlap_deduped() -> None:
    """Same DEDUPE_KEYS on different calendar days: outside-window row kept; overlap uses new."""
    d = {k: [1, 1] for k in KEYS}
    d["qty"] = [1, 2]
    d["sku"] = ["x", "x"]
    old = pd.DataFrame(d)
    old["invoice_date"] = pd.to_datetime(["2020-01-01", "2024-05-01"])
    new = pd.DataFrame({k: [1] for k in KEYS} | {"qty": [99], "sku": ["z"]})
    new["invoice_date"] = pd.to_datetime(["2024-05-15"])
    win = (pd.Timestamp("2024-05-01"), pd.Timestamp("2024-05-31"))
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "old.parquet"
        old.to_parquet(p, index=False)
        out = Path(td) / "out.parquet"
        _merge_with_duckdb(
            p,
            new,
            out,
            KEYS,
            "invoice_date",
            None,
            None,
            overlap_date_bounds=win,
        )
        r = pd.read_parquet(out)
    assert len(r) == 2
    jan = r[r["invoice_date"] == pd.Timestamp("2020-01-01")]
    assert len(jan) == 1 and int(jan["qty"].iloc[0]) == 1
    may = r[r["invoice_date"] == pd.Timestamp("2024-05-15")]
    assert len(may) == 1 and int(may["qty"].iloc[0]) == 99
