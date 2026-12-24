"""
Merge two sales Excel extracts into one schema-aligned dataset (Excel + Parquet-ready).

Transforms
----------
File 1 (reference schema / column order):
  - Normalize headers like ``sales_merging`` (matches existing ``sales.parquet`` conventions).
  - Rename ``territory_code`` -> ``territory``.

File 2:
  - Same header normalization.
  - Drop redundant distribution columns only (duplicate / name-only / truncated headers),
    but **never** drop ``distribution_channel_code``.
  - Map ``sku_id`` or ``sku_code`` → ``sku_no`` (same role as file 1 / parquet).
  - Rename ``site_discount`` (from ``Site Discount``) -> ``inbill`` to align with file 1.
  - Rename ``territory_code`` -> ``territory`` if present.

Then: concat, optional dedupe, robust ``invoice_date`` parse, parquet-safe dtypes.

Usage (from repo root)::

    python scripts/merge_two_sales_excels.py \\
        --file1 path/to/original.xlsx \\
        --file2 path/to/second.xlsx \\
        --out-xlsx data/raw/new_sales/merged_sales.xlsx \\
        --out-parquet data/raw/merged_sales.parquet
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.sales_merging import (  # noqa: E402
    DATE_COL,
    DEDUPE_KEYS,
    _maybe_dedupe_sales,
    coerce_invoice_date,
    make_columns_parquet_safe,
    normalize_columns,
    _read_excel_one,
)


def _distribution_channel_cols_to_drop(columns: list[str]) -> list[str]:
    """
    File 2: remove redundant channel columns (name / Excel dupes / truncated ``distribution``).

    Never drops ``distribution_channel_code``.

    If there is no ``distribution_channel_code`` column, keeps a lone
    ``distribution_channel`` so it can be renamed to ``distribution_channel_code``.
    """
    out: list[str] = []
    has_code = "distribution_channel_code" in columns
    for c in columns:
        if c == "distribution_channel_code":
            continue
        if c == "distribution":
            out.append(c)
            continue
        if re.match(r"^distribution_\d+$", c):
            out.append(c)
            continue
        if not c.startswith("distribution_channel"):
            continue
        # Lone generic column (often just the numeric channel id) — keep for rename.
        if not has_code and c == "distribution_channel":
            continue
        out.append(c)
    return sorted(set(out))


def _read_normalized(path: Path) -> pd.DataFrame:
    df = _read_excel_one(path)
    return normalize_columns(df)


def prepare_file_one(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    if "territory_code" in df.columns:
        df = df.rename(columns={"territory_code": "territory"})
    return df


def prepare_file_two(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    drop_cols = _distribution_channel_cols_to_drop(list(df.columns))
    if drop_cols:
        df = df.drop(columns=drop_cols, errors="ignore")

    # Second export uses SKU Id / SKU code — align to sales.parquet ``sku_no``.
    if "sku_id" in df.columns:
        df = df.drop(columns=["sku_no"], errors="ignore")
        df = df.rename(columns={"sku_id": "sku_no"})
    elif "sku_code" in df.columns:
        df = df.drop(columns=["sku_no"], errors="ignore")
        df = df.rename(columns={"sku_code": "sku_no"})

    # Excel sometimes has numeric channel only under `distribution_channel`; promote to canonical name.
    if "distribution_channel_code" not in df.columns and "distribution_channel" in df.columns:
        df = df.rename(columns={"distribution_channel": "distribution_channel_code"})

    if "site_discount" in df.columns:
        if "inbill" in df.columns:
            df = df.drop(columns=["inbill"])
        df = df.rename(columns={"site_discount": "inbill"})

    if "territory_code" in df.columns:
        df = df.rename(columns={"territory_code": "territory"})
    return df


def align_to_reference(ref: pd.DataFrame, other: pd.DataFrame) -> pd.DataFrame:
    """Reindex to reference column order; missing columns become nullable."""
    cols = [c for c in ref.columns]
    return other.reindex(columns=cols)


def main() -> None:
    parser = argparse.ArgumentParser(description="Merge two sales Excels → aligned + parquet-ready.")
    parser.add_argument("--file1", required=True, type=Path, help="Original-format Excel.")
    parser.add_argument("--file2", required=True, type=Path, help="Second Excel (site_discount → inbill, drop channel cols).")
    parser.add_argument(
        "--out-xlsx",
        type=Path,
        default=None,
        help="Optional merged .xlsx output path.",
    )
    parser.add_argument(
        "--out-parquet",
        type=Path,
        default=None,
        help="Optional merged .parquet output path.",
    )
    parser.add_argument(
        "--no-dedupe",
        action="store_true",
        help="Skip dedupe (see sales_merging.DEDUPE_KEYS when enabled).",
    )
    args = parser.parse_args()

    print(f"Reading file1: {args.file1}")
    f1 = prepare_file_one(_read_normalized(args.file1))
    print(f"Reading file2: {args.file2}")
    f2 = prepare_file_two(_read_normalized(args.file2))

    extra_f2 = set(f2.columns) - set(f1.columns)
    if extra_f2:
        print(f"Dropping extra file2-only columns before concat: {sorted(extra_f2)}")
        f2 = f2[[c for c in f2.columns if c in f1.columns]]

    missing_f2 = set(f1.columns) - set(f2.columns)
    if missing_f2:
        print(f"File2 missing columns vs file1 (will be NA for those rows): {sorted(missing_f2)}")

    f2_aligned = align_to_reference(f1, f2)

    merged = pd.concat([f1, f2_aligned], ignore_index=True)
    if not args.no_dedupe:
        merged = _maybe_dedupe_sales(merged, DEDUPE_KEYS)

    merged = coerce_invoice_date(merged, DATE_COL, "merged excel batch")
    merged = make_columns_parquet_safe(merged, DATE_COL)

    if args.out_xlsx:
        args.out_xlsx.parent.mkdir(parents=True, exist_ok=True)
        merged.to_excel(args.out_xlsx, index=False, engine="openpyxl")
        print(f"Wrote Excel: {args.out_xlsx.resolve()}")

    if args.out_parquet:
        args.out_parquet.parent.mkdir(parents=True, exist_ok=True)
        merged.to_parquet(args.out_parquet, index=False, engine="pyarrow", compression="snappy")
        print(f"Wrote Parquet: {args.out_parquet.resolve()}")

    if not args.out_xlsx and not args.out_parquet:
        parser.error("Provide at least one of --out-xlsx / --out-parquet")

    print(f"Merged rows: {len(merged):,}  Columns: {len(merged.columns)}")


if __name__ == "__main__":
    main()
