"""
Ad-hoc diagnostics: which sales keys did not map to masters.

**SKU join coverage** (same canonical key as `src.build_processed` via `_sku_join_key_sql`):
- *Row coverage* — % of sales rows (with dealer + invoice_date) whose SKU joins Product Master.
- *Distinct-SKU coverage* — % of unique normalized SKU keys in sales that exist in Product Master.
  Unmapped SKUs are listed with row counts (volume of sales hitting unknown products).

**Dealer / customer coverage** (optional):
- Distinct `dealer_code` (or `Cols.DEALER_ID`) in sales that are **not** in the dealer master
  column `Cols.DEALER_DIM_ID` (default `"Customer"`). Align that config field with the column
  that should match `dealer_code` in sales (often cast both to string).

Uses `data/raw/all_dealers.parquet` if present; otherwise `data/raw/all_dealers.xlsx`.

Run from repo root:

  python scripts/check_sales_master_mapping.py
  python scripts/check_sales_master_mapping.py --limit 200
  python scripts/check_sales_master_mapping.py --csv-sku unmapped_skus.csv --csv-dealer unmapped_dealers.csv
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import duckdb
import pandas as pd

# Repo root = parent of scripts/
ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from build_processed import _sku_join_key_sql  # noqa: E402
from config import Cols, Paths  # noqa: E402


def _load_products_df(paths: Paths, cols: Cols) -> pd.DataFrame:
    products_df = pd.read_excel(paths.RAW_PRODUCTS_XLSX)
    products_df.columns = products_df.columns.astype(str).str.strip()
    string_cols = [
        cols.BASEPRODUCT_ID,
        cols.BASEPRODUCT_NAME,
        cols.CATEGORY_CODE,
        cols.CATEGORY_NAME,
        cols.SUBCATEGORY_CODE,
        cols.SUBCATEGORY_NAME,
        cols.SUBBRAND_CODE,
        cols.SUBBRAND_NAME,
    ]
    for c in string_cols:
        if c in products_df.columns:
            products_df[c] = products_df[c].astype(str).str.strip()
    if cols.SKU_KEY_IN_PRODUCTS not in products_df.columns:
        raise SystemExit(
            f"Product master missing column {cols.SKU_KEY_IN_PRODUCTS!r} "
            f"(available: {list(products_df.columns)})"
        )
    return products_df


def main() -> None:
    ap = argparse.ArgumentParser(description="Report unmapped SKUs and dealers vs masters.")
    ap.add_argument("--limit", type=int, default=100, help="Max rows to print per section")
    ap.add_argument("--csv-sku", type=Path, default=None, help="Write all unmapped SKU stats to CSV")
    ap.add_argument("--csv-dealer", type=Path, default=None, help="Write all unmapped dealer ids to CSV")
    args = ap.parse_args()

    paths = Paths()
    cols = Cols()
    sales_p = (ROOT / paths.RAW_SALES_PARQUET).resolve()
    prod_x = (ROOT / paths.RAW_PRODUCTS_XLSX).resolve()
    dealer_p = (ROOT / paths.RAW_DEALERS_PARQUET).resolve()
    dealer_x = (ROOT / "data/raw/all_dealers.xlsx").resolve()

    if not sales_p.is_file():
        raise SystemExit(f"Missing sales parquet: {sales_p}")
    if not prod_x.is_file():
        raise SystemExit(f"Missing product master: {prod_x}")

    con = duckdb.connect(database=":memory:")
    con.execute("PRAGMA threads=8;")

    products_df = _load_products_df(paths, cols)
    con.register("products_df", products_df)

    con.execute(
        f"""
        CREATE TEMP TABLE dim_sku AS
        SELECT DISTINCT {_sku_join_key_sql(cols.SKU_KEY_IN_PRODUCTS)} AS sku_key
        FROM products_df
        WHERE {_sku_join_key_sql(cols.SKU_KEY_IN_PRODUCTS)} IS NOT NULL
        """
    )

    sku_key_expr = _sku_join_key_sql(cols.SKU_KEY_IN_SALES)
    con.execute(
        f"""
        CREATE TEMP VIEW sales_sku_rows AS
        SELECT
          trim(cast({cols.SKU_KEY_IN_SALES} AS VARCHAR)) AS sku_raw,
          {sku_key_expr} AS sku_join_key
        FROM read_parquet('{sales_p.as_posix()}')
        WHERE {cols.DEALER_ID} IS NOT NULL
          AND {cols.INVOICE_DATE} IS NOT NULL
        """
    )

    # Row-level SKU coverage (same spirit as build smoke: sales rows with a matching dim sku)
    total_rows, matched_rows, distinct_sales_sku, distinct_matched_sku = con.execute(
        """
        SELECT
          (SELECT COUNT(*) FROM sales_sku_rows WHERE sku_join_key IS NOT NULL) AS total_keyed,
          (
            SELECT COUNT(*)
            FROM sales_sku_rows s
            INNER JOIN dim_sku d ON s.sku_join_key = d.sku_key
            WHERE s.sku_join_key IS NOT NULL
          ) AS matched_keyed,
          (SELECT COUNT(DISTINCT sku_join_key) FROM sales_sku_rows WHERE sku_join_key IS NOT NULL) AS dist_sales,
          (
            SELECT COUNT(DISTINCT s.sku_join_key)
            FROM sales_sku_rows s
            INNER JOIN dim_sku d ON s.sku_join_key = d.sku_key
            WHERE s.sku_join_key IS NOT NULL
          ) AS dist_matched
        """
    ).fetchone()

    total_rows = int(total_rows or 0)
    matched_rows = int(matched_rows or 0)
    distinct_sales_sku = int(distinct_sales_sku or 0)
    distinct_matched_sku = int(distinct_matched_sku or 0)

    row_pct = (100.0 * matched_rows / total_rows) if total_rows else 0.0
    dist_pct = (100.0 * distinct_matched_sku / distinct_sales_sku) if distinct_sales_sku else 0.0

    print("=== SKU mapping (sales ↔ Product Master) ===")
    print(f"Product master distinct sku_key count: {con.execute('SELECT COUNT(*) FROM dim_sku').fetchone()[0]}")
    print(f"Sales rows with non-null join key:     {total_rows}")
    print(f"Sales rows matched to master:          {matched_rows}  ({row_pct:.2f}% row coverage)")
    print(f"Distinct sales join keys:              {distinct_sales_sku}")
    print(f"Distinct sales keys matched:           {distinct_matched_sku}  ({dist_pct:.2f}% distinct-SKU coverage)")
    print()

    unmapped_sql = f"""
    SELECT
      s.sku_join_key,
      MIN(s.sku_raw) AS sample_raw_sku,
      COUNT(*) AS row_count
    FROM sales_sku_rows s
    LEFT JOIN dim_sku d ON s.sku_join_key = d.sku_key
    WHERE s.sku_join_key IS NOT NULL
      AND d.sku_key IS NULL
    GROUP BY 1
    ORDER BY row_count DESC
    """

    if args.csv_sku:
        con.execute(f"COPY ({unmapped_sql}) TO '{args.csv_sku.as_posix()}' (HEADER, DELIMITER ',')")
        print(f"Wrote unmapped SKU summary: {args.csv_sku.resolve()}")

    print(f"Top {args.limit} unmapped sku_join_key values (by row volume):")
    rows = con.execute(f"{unmapped_sql} LIMIT {int(args.limit)}").fetchall()
    for sku_key, sample_raw, cnt in rows:
        print(f"  {cnt:10d}  join_key={sku_key!r}  sample_raw={sample_raw!r}")
    if not rows:
        print("  (none)")
    print()

    # --- Dealer master coverage ---
    master_from: str
    master_label: str
    if dealer_p.is_file():
        master_from = f"read_parquet('{dealer_p.as_posix()}')"
        master_label = str(dealer_p)
    elif dealer_x.is_file():
        dealers_df = pd.read_excel(dealer_x)
        dealers_df.columns = dealers_df.columns.astype(str).str.strip()
        con.register("dealers_master_df", dealers_df)
        master_from = "dealers_master_df"
        master_label = str(dealer_x)
    else:
        print("=== Dealer mapping ===")
        print(f"Skipped: no dealer master at {dealer_p} or {dealer_x}")
        print("  (Export all_dealers to parquet or xlsx under data/raw/.)")
        return

    master_col = cols.DEALER_DIM_ID
    # Inspect columns once for a clearer error
    dcols = con.execute(f"SELECT * FROM {master_from} LIMIT 0").description
    dnames = [c[0] for c in dcols]
    if master_col not in dnames:
        raise SystemExit(
            f"Dealer master missing column {master_col!r}. Available: {dnames}. "
            "Adjust Cols.DEALER_DIM_ID in src/config.py to match the id column that should align with sales dealer_code."
        )

    dealer_sql = f"""
    WITH sales_d AS (
      SELECT DISTINCT lower(trim(cast({cols.DEALER_ID} AS VARCHAR))) AS dealer_id
      FROM read_parquet('{sales_p.as_posix()}')
      WHERE {cols.DEALER_ID} IS NOT NULL
    ),
    master_d AS (
      SELECT DISTINCT lower(trim(cast({master_col} AS VARCHAR))) AS dealer_id
      FROM {master_from}
      WHERE {master_col} IS NOT NULL
    )
    SELECT s.dealer_id
    FROM sales_d s
    LEFT JOIN master_d m ON s.dealer_id = m.dealer_id
    WHERE m.dealer_id IS NULL
    ORDER BY 1
    """

    unmapped_dealers = con.execute(dealer_sql).fetchall()
    sales_dist = con.execute(
        f"SELECT COUNT(DISTINCT lower(trim(cast({cols.DEALER_ID} AS VARCHAR)))) "
        f"FROM read_parquet('{sales_p.as_posix()}') WHERE {cols.DEALER_ID} IS NOT NULL"
    ).fetchone()[0]
    sales_dist = int(sales_dist or 0)
    um = len(unmapped_dealers)
    print(f"=== Dealer mapping (sales ↔ dealer master: {master_label}) ===")
    print(f"Distinct dealer ids in sales:        {sales_dist}")
    print(f"Distinct sales ids not in master:  {um}  ({(100.0 * um / sales_dist):.2f}% of distinct sales dealers)" if sales_dist else f"Distinct sales ids not in master:  {um}")

    if args.csv_dealer:
        con.execute(
            f"COPY ({dealer_sql}) TO '{args.csv_dealer.as_posix()}' (HEADER, DELIMITER ',')"
        )
        print(f"Wrote unmapped dealer ids: {args.csv_dealer.resolve()}")

    print(f"First {args.limit} unmapped dealer ids:")
    for (did,) in unmapped_dealers[: args.limit]:
        print(f"  {did}")
    if not unmapped_dealers:
        print("  (none)")
    elif len(unmapped_dealers) > args.limit:
        print(f"  ... and {len(unmapped_dealers) - args.limit} more")


if __name__ == "__main__":
    main()
