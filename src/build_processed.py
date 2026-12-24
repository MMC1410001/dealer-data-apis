from __future__ import annotations

"""
build_processed.py

Build compact "serving" parquet tables from:
- Raw sales parquet (large, 13M+ rows, object-typed columns)
- Product master (small, ~38k rows)

Outputs (data/processed/)
1) dealer_day_baseproduct.parquet
   dealer_id, invoice_date, channel_id,
   baseproduct_id, baseproduct_name,
   category_code, category_name,
   subcategory_code, subcategory_name,
   subbrand_code, subbrand_name,
   value_sum, volume_sum

2) dealer_day_category.parquet
   dealer_id, invoice_date, channel_id,
   category_code, category_name,
   subcategory_code, subcategory_name,
   value_sum, volume_sum

3) dealer_day_channel.parquet
   dealer_id, invoice_date, channel_id,
   value_sum, volume_sum

4) dealer_day_subbrand.parquet
   dealer_id, invoice_date, channel_id,
   subbrand_code, subbrand_name,
   value_sum, volume_sum

Notes
- value_sum meaning is controlled by Cols.VALUE_COL.
- If you change VALUE_COL to "Sale Amount" formula later, rebuild and APIs remain unchanged.

Usage
  python -m src.build_processed --force
"""

import argparse
from pathlib import Path

import duckdb

from config import Paths, Cols

def _ensure_dir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)


def _sku_join_key_sql(source_expr: str) -> str:
    """
    DuckDB expression: canonical lowercase SKU for joining sales ↔ Product Master.

    Excel often stores skucode as float; CAST to VARCHAR yields '12345.0' while
    sales parquet usually has '12345'. Integer-like values normalize by stripping
    trailing '.0' (and repeated '.00…' from float string forms).

    Product master may left-pad codes with zeros (e.g. '0000012345'); sales may not.
    After trim, leading '0' characters are stripped on both sides so keys align.
    All-zero codes become '0' after strip.
    """
    _raw = f"trim(cast(({source_expr}) AS VARCHAR))"
    _base = f"""CASE
        WHEN ({source_expr}) IS NULL THEN NULL
        WHEN {_raw} = '' THEN NULL
        WHEN lower({_raw}) IN ('nan', 'none', 'null') THEN NULL
        WHEN regexp_full_match({_raw}, '^-?[0-9]+\\.0+$')
          THEN regexp_replace({_raw}, '\\.0+$', '')
        ELSE {_raw}
      END"""
    return f"""lower(
      CASE
        WHEN ({_base}) IS NULL THEN NULL
        WHEN trim(({_base})) = '' THEN NULL
        WHEN ltrim(trim(({_base})), '0') = '' THEN '0'
        ELSE ltrim(trim(({_base})), '0')
      END
    )"""


def build_processed(force: bool = False) -> None:
    paths = Paths()
    cols = Cols()

    _ensure_dir(paths.PROCESSED_DIR)

    out_base = paths.PROCESSED_DIR / "dealer_day_baseproduct.parquet"
    out_cat = paths.PROCESSED_DIR / "dealer_day_category.parquet"
    out_ch = paths.PROCESSED_DIR / "dealer_day_channel.parquet"
    out_sb = paths.PROCESSED_DIR / "dealer_day_subbrand.parquet"
    out_smoke = paths.PROCESSED_DIR / "_build_processed_smokecheck.txt"

    if (
        not force
        and out_base.exists()
        and out_cat.exists()
        and out_ch.exists()
        and out_sb.exists()
    ):
        print("Processed files already exist. Use --force to rebuild.")
        return

    con = duckdb.connect(database=":memory:")
    con.execute("PRAGMA threads=8;")
    con.execute("PRAGMA enable_progress_bar=true;")

    # -----------------------------
    # Load product master (small)
    # -----------------------------
    import pandas as pd

    products_df = pd.read_excel(paths.RAW_PRODUCTS_XLSX)
    products_df.columns = products_df.columns.astype(str).str.strip()

    # Do not astype(str) the SKU column: Excel numeric SKUs become "12345.0" and
    # no longer match sales sku_no. Join uses _sku_join_key_sql on both sides.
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

    con.register("products_df", products_df)

    # -----------------------------
    # Build product dimension
    # All product master columns must be driven by Cols so you can configure once.
    # -----------------------------
    con.execute(
        f"""
        CREATE TEMP TABLE dim_product AS
        SELECT
            {_sku_join_key_sql(cols.SKU_KEY_IN_PRODUCTS)} AS sku_key,

            -- Baseproduct
            COALESCE(
            NULLIF(
                CASE
                WHEN {cols.BASEPRODUCT_ID} IS NULL THEN NULL
                WHEN lower(trim(CAST({cols.BASEPRODUCT_ID} AS VARCHAR))) IN ('', 'nan', 'none', 'null') THEN NULL
                ELSE trim(CAST({cols.BASEPRODUCT_ID} AS VARCHAR))
                END, ''
            ),
            'UNKNOWN'
            ) AS baseproduct_id,

            COALESCE(
            NULLIF(
                CASE
                WHEN {cols.BASEPRODUCT_NAME} IS NULL THEN NULL
                WHEN lower(trim(CAST({cols.BASEPRODUCT_NAME} AS VARCHAR))) IN ('', 'nan', 'none', 'null') THEN NULL
                ELSE trim(CAST({cols.BASEPRODUCT_NAME} AS VARCHAR))
                END, ''
            ),
            'Unknown'
            ) AS baseproduct_name,

            -- Category
            COALESCE(
            NULLIF(
                CASE
                WHEN {cols.CATEGORY_CODE} IS NULL THEN NULL
                WHEN lower(trim(CAST({cols.CATEGORY_CODE} AS VARCHAR))) IN ('', 'nan', 'none', 'null') THEN NULL
                ELSE trim(CAST({cols.CATEGORY_CODE} AS VARCHAR))
                END, ''
            ),
            'UNKNOWN'
            ) AS category_code,

            COALESCE(
            NULLIF(
                CASE
                WHEN {cols.CATEGORY_NAME} IS NULL THEN NULL
                WHEN lower(trim(CAST({cols.CATEGORY_NAME} AS VARCHAR))) IN ('', 'nan', 'none', 'null') THEN NULL
                ELSE trim(CAST({cols.CATEGORY_NAME} AS VARCHAR))
                END, ''
            ),
            'Unknown'
            ) AS category_name,

            -- Subcategory
            COALESCE(
            NULLIF(
                CASE
                WHEN {cols.SUBCATEGORY_CODE} IS NULL THEN NULL
                WHEN lower(trim(CAST({cols.SUBCATEGORY_CODE} AS VARCHAR))) IN ('', 'nan', 'none', 'null') THEN NULL
                ELSE trim(CAST({cols.SUBCATEGORY_CODE} AS VARCHAR))
                END, ''
            ),
            'UNKNOWN'
            ) AS subcategory_code,

            COALESCE(
            NULLIF(
                CASE
                WHEN {cols.SUBCATEGORY_NAME} IS NULL THEN NULL
                WHEN lower(trim(CAST({cols.SUBCATEGORY_NAME} AS VARCHAR))) IN ('', 'nan', 'none', 'null') THEN NULL
                ELSE trim(CAST({cols.SUBCATEGORY_NAME} AS VARCHAR))
                END, ''
            ),
            'Unknown'
            ) AS subcategory_name,

            -- Subbrand: force "Others" if missing
            COALESCE(
            NULLIF(
                CASE
                WHEN {cols.SUBBRAND_CODE} IS NULL THEN NULL
                WHEN lower(trim(CAST({cols.SUBBRAND_CODE} AS VARCHAR))) IN ('', 'nan', 'none', 'null') THEN NULL
                ELSE trim(CAST({cols.SUBBRAND_CODE} AS VARCHAR))
                END, ''
            ),
            'UNKNOWN'
            ) AS subbrand_code,

            COALESCE(
            NULLIF(
                CASE
                WHEN {cols.SUBBRAND_NAME} IS NULL THEN NULL
                WHEN lower(trim(CAST({cols.SUBBRAND_NAME} AS VARCHAR))) IN ('', 'nan', 'none', 'null') THEN NULL
                ELSE trim(CAST({cols.SUBBRAND_NAME} AS VARCHAR))
                END, ''
            ),
            'Others'
            ) AS subbrand_name

        FROM products_df
        WHERE {_sku_join_key_sql(cols.SKU_KEY_IN_PRODUCTS)} IS NOT NULL
        """
    )

    # -----------------------------
    # Helpers: parsing
    # -----------------------------
    def num(expr: str) -> str:
        return f"try_cast(regexp_replace(trim({expr}), ',', '', 'g') as DOUBLE)"

    def parse_date(expr: str) -> str:
        return f"""
        COALESCE(
          try_strptime(CAST({expr} AS VARCHAR), '%Y-%m-%d'),
          try_strptime(CAST({expr} AS VARCHAR), '%d-%m-%Y'),
          try_strptime(CAST({expr} AS VARCHAR), '%d/%m/%Y'),
          try_cast({expr} AS DATE)
        )
        """

    # -----------------------------
    # Normalize sales (big, streamed)
    # -----------------------------
    con.execute(
        f"""
        CREATE TEMP VIEW sales_norm AS
        SELECT
            CAST({cols.DEALER_ID} AS VARCHAR)        AS dealer_id,
            CAST({cols.CHANNEL_ID} AS VARCHAR)       AS channel_id,
            {parse_date(cols.INVOICE_DATE)}          AS invoice_date,

            {num(cols.VALUE_COL)}                    AS value_amt,
            {num(cols.VOLUME_COL)}                   AS volume_ltr,

            {_sku_join_key_sql(cols.SKU_KEY_IN_SALES)} AS sku_key
        FROM read_parquet('{paths.RAW_SALES_PARQUET.as_posix()}')
        WHERE {cols.DEALER_ID} IS NOT NULL
          AND {cols.INVOICE_DATE} IS NOT NULL
        """
    )

    con.execute(
        """
        CREATE TEMP VIEW sales_norm_valid AS
        SELECT *
        FROM sales_norm
        WHERE invoice_date IS NOT NULL
        """
    )

    # -----------------------------
    # Enrich with product attributes
    # -----------------------------
    con.execute(
        """
        CREATE TEMP VIEW sales_enriched AS
        SELECT
            s.dealer_id,
            s.channel_id,
            s.invoice_date,
            s.value_amt,
            s.volume_ltr,

            p.baseproduct_id,
            p.baseproduct_name,

            p.category_code,
            p.category_name,

            p.subcategory_code,
            p.subcategory_name,

            p.subbrand_code,
            p.subbrand_name
        FROM sales_norm_valid s
        LEFT JOIN dim_product p
        ON s.sku_key = p.sku_key
        """
    )

    # -----------------------------
    # Write serving tables
    # -----------------------------
    con.execute(
        f"""
        COPY (
            SELECT
                dealer_id,
                invoice_date,
                channel_id,

                baseproduct_id,
                baseproduct_name,

                category_code,
                category_name,

                subcategory_code,
                subcategory_name,

                subbrand_code,
                subbrand_name,

                SUM(COALESCE(value_amt, 0))  AS value_sum,
                SUM(COALESCE(volume_ltr, 0)) AS volume_sum
            FROM sales_enriched
            GROUP BY 1,2,3,4,5,6,7,8,9,10,11
            ORDER BY dealer_id, invoice_date
        )
        TO '{out_base.as_posix()}'
        (FORMAT 'parquet', COMPRESSION 'zstd');
        """
    )

    con.execute(
        f"""
        COPY (
            SELECT
                dealer_id,
                invoice_date,
                channel_id,

                category_code,
                category_name,

                subcategory_code,
                subcategory_name,

                SUM(COALESCE(value_amt, 0))  AS value_sum,
                SUM(COALESCE(volume_ltr, 0)) AS volume_sum
            FROM sales_enriched
            GROUP BY 1,2,3,4,5,6,7
            ORDER BY dealer_id, invoice_date
        )
        TO '{out_cat.as_posix()}'
        (FORMAT 'parquet', COMPRESSION 'zstd');
        """
    )

    con.execute(
        f"""
        COPY (
            SELECT
                dealer_id,
                invoice_date,
                channel_id,
                SUM(COALESCE(value_amt, 0))  AS value_sum,
                SUM(COALESCE(volume_ltr, 0)) AS volume_sum
            FROM sales_enriched
            GROUP BY 1,2,3
            ORDER BY dealer_id, invoice_date
        )
        TO '{out_ch.as_posix()}'
        (FORMAT 'parquet', COMPRESSION 'zstd');
        """
    )

    con.execute(
        f"""
        COPY (
            SELECT
                dealer_id,
                invoice_date,
                channel_id,

                subbrand_code,
                subbrand_name,

                SUM(COALESCE(value_amt, 0))  AS value_sum,
                SUM(COALESCE(volume_ltr, 0)) AS volume_sum
            FROM sales_enriched
            GROUP BY 1,2,3,4,5
            ORDER BY dealer_id, invoice_date
        )
        TO '{out_sb.as_posix()}'
        (FORMAT 'parquet', COMPRESSION 'zstd');
        """
    )

    # -----------------------------
    # Smoke checks (detect empties fast)
    # -----------------------------
    sales_valid_cnt = int(con.execute("SELECT COUNT(*) FROM sales_norm_valid").fetchone()[0] or 0)
    sales_min_dt, sales_max_dt = con.execute(
        "SELECT MIN(invoice_date), MAX(invoice_date) FROM sales_norm_valid"
    ).fetchone()

    # SKU join coverage (how many sales rows matched dim_product)
    join_cov = con.execute(
        """
        SELECT
          SUM(CASE WHEN baseproduct_id IS NOT NULL THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS cov
        FROM sales_enriched
        """
    ).fetchone()[0]
    join_cov_pct = float(join_cov or 0) * 100.0

    def _count_parquet(fp: Path) -> int:
        return int(con.execute(f"SELECT COUNT(*) FROM read_parquet('{fp.as_posix()}')").fetchone()[0] or 0)

    base_cnt = _count_parquet(out_base)
    cat_cnt = _count_parquet(out_cat)
    ch_cnt = _count_parquet(out_ch)
    sb_cnt = _count_parquet(out_sb)

    smoke_text = "\n".join(
        [
            "BUILD_PROCESSED SMOKE CHECK",
            f"raw_sales: {paths.RAW_SALES_PARQUET}",
            f"product_master: {paths.RAW_PRODUCTS_XLSX}",
            "",
            f"sales_norm_valid rows: {sales_valid_cnt}",
            f"sales_norm_valid min/max invoice_date: {sales_min_dt} / {sales_max_dt}",
            f"sku_join_coverage_pct (sales_enriched): {join_cov_pct:.2f}%",
            "",
            f"dealer_day_baseproduct rows: {base_cnt}",
            f"dealer_day_category rows:    {cat_cnt}",
            f"dealer_day_channel rows:     {ch_cnt}",
            f"dealer_day_subbrand rows:    {sb_cnt}",
            "",
            "If sales_norm_valid rows is 0 -> invoice_date parsing is failing (check Cols.INVOICE_DATE format).",
            "If sku_join_coverage_pct is very low -> SKU keys mismatch (see scripts/check_sales_master_mapping.py).",
        ]
    )
    out_smoke.write_text(smoke_text, encoding="utf-8")

    print("✅ Built processed serving tables:")
    print(" -", out_base)
    print(" -", out_cat)
    print(" -", out_ch)
    print(" -", out_sb)
    print("🧪 Smoke check written to:", out_smoke)
    print(f"   sales_norm_valid rows: {sales_valid_cnt}")
    print(f"   min/max invoice_date:  {sales_min_dt} / {sales_max_dt}")
    print(f"   sku join coverage:     {join_cov_pct:.2f}%")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="Rebuild even if processed files exist")
    args = ap.parse_args()
    build_processed(force=args.force)
