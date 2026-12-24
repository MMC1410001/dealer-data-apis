from __future__ import annotations

"""
healthcheck_data.py

Purpose
-------
Runs data-health checks to explain why processed/API numbers may differ from raw sales.

Checks covered
--------------
1. Raw sales row count
2. Billing type distribution
3. Invoice date parse success/failure
4. Value column parse success/failure
5. Volume column parse success/failure
6. Product master duplicate SKU keys
7. SKU join coverage from sales -> product master
8. Unmatched SKU count
9. Raw vs processed comparison at dealer_id + invoice_date + channel_id level
10. Processed table row counts
11. Date min/max in raw and processed

Usage
-----
python -m src.healthcheck_data

or

python src/healthcheck_data.py
"""

import math
from pathlib import Path

import duckdb
import pandas as pd

from config import Paths, Cols


def pct(part: int | float, whole: int | float) -> float:
    if not whole:
        return 0.0
    return round((part / whole) * 100.0, 4)


def print_section(title: str) -> None:
    print("\n" + "=" * 100)
    print(title)
    print("=" * 100)


def q(con: duckdb.DuckDBPyConnection, sql: str) -> pd.DataFrame:
    return con.execute(sql).df()


def scalar(con: duckdb.DuckDBPyConnection, sql: str):
    return con.execute(sql).fetchone()[0]


def build_healthcheck() -> None:
    paths = Paths()
    cols = Cols()

    processed_dir = paths.PROCESSED_DIR
    out_dir = processed_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    out_report = out_dir / "healthcheck_report.txt"
    out_mismatch = out_dir / "healthcheck_raw_vs_processed_mismatch_top100.parquet"
    out_duplicate_skus = out_dir / "healthcheck_duplicate_product_skus.parquet"
    out_unmatched_skus = out_dir / "healthcheck_unmatched_sales_skus_top100.parquet"
    out_failed_dates = out_dir / "healthcheck_failed_date_samples.parquet"

    dealer_day_channel_fp = processed_dir / "dealer_day_channel.parquet"

    con = duckdb.connect(database=":memory:")
    con.execute("PRAGMA threads=8;")
    con.execute("PRAGMA enable_progress_bar=true;")

    # -------------------------------------------------------------------------
    # Parse helpers (same logic style as build_processed.py)
    # -------------------------------------------------------------------------
    def num(expr: str) -> str:
        return f"try_cast(regexp_replace(trim(CAST({expr} AS VARCHAR)), ',', '', 'g') as DOUBLE)"

    def parse_date(expr: str) -> str:
        return f"""
        COALESCE(
          try_strptime(CAST({expr} AS VARCHAR), '%Y-%m-%d'),
          try_strptime(CAST({expr} AS VARCHAR), '%d-%m-%Y'),
          try_strptime(CAST({expr} AS VARCHAR), '%d/%m/%Y'),
          try_cast({expr} AS DATE)
        )
        """

    # -------------------------------------------------------------------------
    # Load product master into DuckDB
    # -------------------------------------------------------------------------
    print_section("LOADING PRODUCT MASTER")
    products_df = pd.read_excel(paths.RAW_PRODUCTS_XLSX)

    string_cols = [
        cols.SKU_KEY_IN_PRODUCTS,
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

    # Product dimension exactly like build_processed
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE dim_product AS
        SELECT
            CASE
              WHEN {cols.SKU_KEY_IN_PRODUCTS} IS NULL THEN NULL
              WHEN lower(trim(CAST({cols.SKU_KEY_IN_PRODUCTS} AS VARCHAR))) IN ('', 'nan', 'none', 'null') THEN NULL
              ELSE trim(CAST({cols.SKU_KEY_IN_PRODUCTS} AS VARCHAR))
            END AS sku_key,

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
        WHERE
          CASE
            WHEN {cols.SKU_KEY_IN_PRODUCTS} IS NULL THEN NULL
            WHEN lower(trim(CAST({cols.SKU_KEY_IN_PRODUCTS} AS VARCHAR))) IN ('', 'nan', 'none', 'null') THEN NULL
            ELSE trim(CAST({cols.SKU_KEY_IN_PRODUCTS} AS VARCHAR))
          END IS NOT NULL
        """
    )

    # -------------------------------------------------------------------------
    # Raw sales stats
    # -------------------------------------------------------------------------
    print_section("RAW SALES HEALTH CHECKS")

    raw_total_rows = scalar(
        con,
        f"SELECT COUNT(*) FROM read_parquet('{paths.RAW_SALES_PARQUET.as_posix()}')"
    )

    billing_dist = q(
        con,
        f"""
        SELECT
            CAST({cols.TRANSACTION_TYPE} AS VARCHAR) AS billing_type,
            COUNT(*) AS row_count
        FROM read_parquet('{paths.RAW_SALES_PARQUET.as_posix()}')
        GROUP BY 1
        ORDER BY row_count DESC
        """
    )

    zf2_rows = scalar(
        con,
        f"""
        SELECT COUNT(*)
        FROM read_parquet('{paths.RAW_SALES_PARQUET.as_posix()}')
        WHERE CAST({cols.TRANSACTION_TYPE} AS VARCHAR) = 'ZF2'
        """
    )

    parsed_date_total = scalar(
        con,
        f"""
        SELECT COUNT({parse_date(cols.INVOICE_DATE)})
        FROM read_parquet('{paths.RAW_SALES_PARQUET.as_posix()}')
        WHERE CAST({cols.TRANSACTION_TYPE} AS VARCHAR) = 'ZF2'
        """
    )

    failed_date_total = zf2_rows - parsed_date_total

    parsed_value_total = scalar(
        con,
        f"""
        SELECT COUNT({num(cols.VALUE_COL)})
        FROM read_parquet('{paths.RAW_SALES_PARQUET.as_posix()}')
        WHERE CAST({cols.TRANSACTION_TYPE} AS VARCHAR) = 'ZF2'
        """
    )

    failed_value_total = zf2_rows - parsed_value_total

    parsed_volume_total = scalar(
        con,
        f"""
        SELECT COUNT({num(cols.VOLUME_COL)})
        FROM read_parquet('{paths.RAW_SALES_PARQUET.as_posix()}')
        WHERE CAST({cols.TRANSACTION_TYPE} AS VARCHAR) = 'ZF2'
        """
    )

    failed_volume_total = zf2_rows - parsed_volume_total

    raw_min_max = con.execute(
        f"""
        SELECT
            MIN({parse_date(cols.INVOICE_DATE)}) AS min_dt,
            MAX({parse_date(cols.INVOICE_DATE)}) AS max_dt
        FROM read_parquet('{paths.RAW_SALES_PARQUET.as_posix()}')
        WHERE CAST({cols.TRANSACTION_TYPE} AS VARCHAR) = 'ZF2'
        """
    ).fetchone()
    raw_min_dt, raw_max_dt = raw_min_max

    failed_date_samples = q(
        con,
        f"""
        SELECT
            CAST({cols.INVOICE_DATE} AS VARCHAR) AS raw_invoice_date,
            COUNT(*) AS row_count
        FROM read_parquet('{paths.RAW_SALES_PARQUET.as_posix()}')
        WHERE CAST({cols.TRANSACTION_TYPE} AS VARCHAR) = 'ZF2'
          AND {parse_date(cols.INVOICE_DATE)} IS NULL
        GROUP BY 1
        ORDER BY row_count DESC
        LIMIT 100
        """
    )
    if len(failed_date_samples):
        failed_date_samples.to_parquet(out_failed_dates, index=False)

    # -------------------------------------------------------------------------
    # Duplicate product SKUs
    # -------------------------------------------------------------------------
    print_section("PRODUCT MASTER HEALTH CHECKS")

    duplicate_skus = q(
        con,
        """
        SELECT
            sku_key,
            COUNT(*) AS sku_count
        FROM dim_product
        GROUP BY 1
        HAVING COUNT(*) > 1
        ORDER BY sku_count DESC, sku_key
        """
    )
    duplicate_sku_keys = len(duplicate_skus)
    duplicate_sku_rows = int(duplicate_skus["sku_count"].sum()) if len(duplicate_skus) else 0
    if len(duplicate_skus):
        duplicate_skus.to_parquet(out_duplicate_skus, index=False)

    # -------------------------------------------------------------------------
    # Raw normalized sales + join coverage
    # -------------------------------------------------------------------------
    print_section("SKU JOIN HEALTH CHECKS")

    con.execute(
        f"""
        CREATE OR REPLACE TEMP VIEW sales_norm AS
        SELECT
            CAST({cols.DEALER_ID} AS VARCHAR) AS dealer_id,
            CAST({cols.CHANNEL_ID} AS VARCHAR) AS channel_id,
            {parse_date(cols.INVOICE_DATE)} AS invoice_date,
            {num(cols.VALUE_COL)} AS value_amt,
            {num(cols.VOLUME_COL)} AS volume_ltr,
            CAST({cols.SKU_KEY_IN_SALES} AS VARCHAR) AS sku_key,
            CAST({cols.TRANSACTION_TYPE} AS VARCHAR) AS billing_type
        FROM read_parquet('{paths.RAW_SALES_PARQUET.as_posix()}')
        WHERE {cols.DEALER_ID} IS NOT NULL
          AND {cols.INVOICE_DATE} IS NOT NULL
          AND CAST({cols.TRANSACTION_TYPE} AS VARCHAR) = 'ZF2'
        """
    )

    con.execute(
        """
        CREATE OR REPLACE TEMP VIEW sales_norm_valid AS
        SELECT *
        FROM sales_norm
        WHERE invoice_date IS NOT NULL
        """
    )

    sales_norm_valid_rows = scalar(con, "SELECT COUNT(*) FROM sales_norm_valid")

    con.execute(
        """
        CREATE OR REPLACE TEMP VIEW sales_enriched_test AS
        SELECT
            s.*,
            p.baseproduct_id
        FROM sales_norm_valid s
        LEFT JOIN dim_product p
          ON lower(trim(s.sku_key)) = lower(trim(p.sku_key))
        """
    )

    join_total_rows = scalar(con, "SELECT COUNT(*) FROM sales_enriched_test")
    join_matched_rows = scalar(
        con,
        "SELECT COUNT(*) FROM sales_enriched_test WHERE baseproduct_id IS NOT NULL"
    )
    join_unmatched_rows = join_total_rows - join_matched_rows
    join_coverage_pct = pct(join_matched_rows, join_total_rows)

    unmatched_skus = q(
        con,
        """
        SELECT
            sku_key,
            COUNT(*) AS sales_rows
        FROM sales_enriched_test
        WHERE baseproduct_id IS NULL
          AND sku_key IS NOT NULL
          AND trim(sku_key) <> ''
        GROUP BY 1
        ORDER BY sales_rows DESC, sku_key
        LIMIT 100
        """
    )
    if len(unmatched_skus):
        unmatched_skus.to_parquet(out_unmatched_skus, index=False)

    # -------------------------------------------------------------------------
    # Processed table counts and min/max dates
    # -------------------------------------------------------------------------
    print_section("PROCESSED FILE HEALTH CHECKS")

    processed_exists = dealer_day_channel_fp.exists()
    processed_channel_rows = None
    processed_min_dt = None
    processed_max_dt = None

    if processed_exists:
        processed_channel_rows = scalar(
            con,
            f"SELECT COUNT(*) FROM read_parquet('{dealer_day_channel_fp.as_posix()}')"
        )
        processed_min_dt, processed_max_dt = con.execute(
            f"""
            SELECT MIN(invoice_date), MAX(invoice_date)
            FROM read_parquet('{dealer_day_channel_fp.as_posix()}')
            """
        ).fetchone()

    base_fp = processed_dir / "dealer_day_baseproduct.parquet"
    cat_fp = processed_dir / "dealer_day_category.parquet"
    sb_fp = processed_dir / "dealer_day_subbrand.parquet"

    processed_base_rows = scalar(con, f"SELECT COUNT(*) FROM read_parquet('{base_fp.as_posix()}')") if base_fp.exists() else None
    processed_cat_rows = scalar(con, f"SELECT COUNT(*) FROM read_parquet('{cat_fp.as_posix()}')") if cat_fp.exists() else None
    processed_sb_rows = scalar(con, f"SELECT COUNT(*) FROM read_parquet('{sb_fp.as_posix()}')") if sb_fp.exists() else None

    # -------------------------------------------------------------------------
    # Raw vs processed comparison at dealer/day/channel
    # -------------------------------------------------------------------------
    print_section("RAW VS PROCESSED COMPARISON")

    mismatch_count = None
    mismatch_max_abs_diff = None
    mismatch_sum_abs_diff = None
    raw_group_count = None
    processed_group_count = None

    if processed_exists:
        con.execute(
            f"""
            CREATE OR REPLACE TEMP VIEW raw_channel_agg AS
            SELECT
                CAST({cols.DEALER_ID} AS VARCHAR) AS dealer_id,
                {parse_date(cols.INVOICE_DATE)} AS invoice_date,
                CAST({cols.CHANNEL_ID} AS VARCHAR) AS channel_id,
                SUM(COALESCE({num(cols.VALUE_COL)}, 0)) AS raw_value_sum,
                SUM(COALESCE({num(cols.VOLUME_COL)}, 0)) AS raw_volume_sum
            FROM read_parquet('{paths.RAW_SALES_PARQUET.as_posix()}')
            WHERE {cols.DEALER_ID} IS NOT NULL
              AND {cols.INVOICE_DATE} IS NOT NULL
              AND CAST({cols.TRANSACTION_TYPE} AS VARCHAR) = 'ZF2'
              AND {parse_date(cols.INVOICE_DATE)} IS NOT NULL
            GROUP BY 1,2,3
            """
        )

        con.execute(
            f"""
            CREATE OR REPLACE TEMP VIEW processed_channel_agg AS
            SELECT
                CAST(dealer_id AS VARCHAR) AS dealer_id,
                CAST(invoice_date AS DATE) AS invoice_date,
                CAST(channel_id AS VARCHAR) AS channel_id,
                SUM(COALESCE(value_sum, 0)) AS processed_value_sum,
                SUM(COALESCE(volume_sum, 0)) AS processed_volume_sum
            FROM read_parquet('{dealer_day_channel_fp.as_posix()}')
            GROUP BY 1,2,3
            """
        )

        con.execute(
            """
            CREATE OR REPLACE TEMP VIEW raw_vs_processed AS
            SELECT
                COALESCE(r.dealer_id, p.dealer_id) AS dealer_id,
                COALESCE(r.invoice_date, p.invoice_date) AS invoice_date,
                COALESCE(r.channel_id, p.channel_id) AS channel_id,
                r.raw_value_sum,
                p.processed_value_sum,
                r.raw_volume_sum,
                p.processed_volume_sum,
                COALESCE(p.processed_value_sum, 0) - COALESCE(r.raw_value_sum, 0) AS value_diff,
                COALESCE(p.processed_volume_sum, 0) - COALESCE(r.raw_volume_sum, 0) AS volume_diff
            FROM raw_channel_agg r
            FULL OUTER JOIN processed_channel_agg p
              ON r.dealer_id = p.dealer_id
             AND r.invoice_date = p.invoice_date
             AND r.channel_id = p.channel_id
            """
        )

        raw_group_count = scalar(con, "SELECT COUNT(*) FROM raw_channel_agg")
        processed_group_count = scalar(con, "SELECT COUNT(*) FROM processed_channel_agg")

        mismatch_count = scalar(
            con,
            """
            SELECT COUNT(*)
            FROM raw_vs_processed
            WHERE ABS(COALESCE(value_diff, 0)) > 0.0001
               OR ABS(COALESCE(volume_diff, 0)) > 0.0001
            """
        )

        mismatch_max_abs_diff = scalar(
            con,
            """
            SELECT MAX(GREATEST(ABS(COALESCE(value_diff, 0)), ABS(COALESCE(volume_diff, 0))))
            FROM raw_vs_processed
            """
        )

        mismatch_sum_abs_diff = scalar(
            con,
            """
            SELECT
                SUM(ABS(COALESCE(value_diff, 0))) + SUM(ABS(COALESCE(volume_diff, 0)))
            FROM raw_vs_processed
            """
        )

        top_mismatches = q(
            con,
            """
            SELECT *
            FROM raw_vs_processed
            WHERE ABS(COALESCE(value_diff, 0)) > 0.0001
               OR ABS(COALESCE(volume_diff, 0)) > 0.0001
            ORDER BY ABS(COALESCE(value_diff, 0)) DESC, ABS(COALESCE(volume_diff, 0)) DESC
            LIMIT 100
            """
        )
        if len(top_mismatches):
            top_mismatches.to_parquet(out_mismatch, index=False)

    # -------------------------------------------------------------------------
    # Build report
    # -------------------------------------------------------------------------
    report_lines = []

    report_lines.append("DATA HEALTHCHECK REPORT")
    report_lines.append("")

    report_lines.append("1) RAW SALES")
    report_lines.append(f"raw_total_rows: {raw_total_rows:,}")
    report_lines.append(f"zf2_rows: {zf2_rows:,}")
    report_lines.append(f"zf2_row_pct_of_raw: {pct(zf2_rows, raw_total_rows):.4f}%")
    report_lines.append(f"parsed_date_rows_in_zf2: {parsed_date_total:,}")
    report_lines.append(f"failed_date_rows_in_zf2: {failed_date_total:,}")
    report_lines.append(f"date_parse_success_pct_in_zf2: {pct(parsed_date_total, zf2_rows):.4f}%")
    report_lines.append(f"parsed_value_rows_in_zf2: {parsed_value_total:,}")
    report_lines.append(f"failed_value_rows_in_zf2: {failed_value_total:,}")
    report_lines.append(f"value_parse_success_pct_in_zf2: {pct(parsed_value_total, zf2_rows):.4f}%")
    report_lines.append(f"parsed_volume_rows_in_zf2: {parsed_volume_total:,}")
    report_lines.append(f"failed_volume_rows_in_zf2: {failed_volume_total:,}")
    report_lines.append(f"volume_parse_success_pct_in_zf2: {pct(parsed_volume_total, zf2_rows):.4f}%")
    report_lines.append(f"raw_min_invoice_date_zf2: {raw_min_dt}")
    report_lines.append(f"raw_max_invoice_date_zf2: {raw_max_dt}")
    report_lines.append("")

    report_lines.append("2) BILLING TYPE DISTRIBUTION")
    if len(billing_dist):
        for _, row in billing_dist.iterrows():
            report_lines.append(f"{row['billing_type']}: {int(row['row_count']):,}")
    else:
        report_lines.append("No rows found.")
    report_lines.append("")

    report_lines.append("3) PRODUCT MASTER")
    report_lines.append(f"duplicate_sku_keys: {duplicate_sku_keys:,}")
    report_lines.append(f"duplicate_sku_rows_total: {duplicate_sku_rows:,}")
    report_lines.append("")

    report_lines.append("4) SKU JOIN COVERAGE")
    report_lines.append(f"sales_norm_valid_rows: {sales_norm_valid_rows:,}")
    report_lines.append(f"join_total_rows_after_left_join: {join_total_rows:,}")
    report_lines.append(f"join_matched_rows: {join_matched_rows:,}")
    report_lines.append(f"join_unmatched_rows: {join_unmatched_rows:,}")
    report_lines.append(f"join_coverage_pct: {join_coverage_pct:.4f}%")
    report_lines.append("")

    report_lines.append("5) PROCESSED FILES")
    report_lines.append(f"dealer_day_channel_exists: {processed_exists}")
    report_lines.append(f"dealer_day_channel_rows: {processed_channel_rows}")
    report_lines.append(f"dealer_day_channel_min_invoice_date: {processed_min_dt}")
    report_lines.append(f"dealer_day_channel_max_invoice_date: {processed_max_dt}")
    report_lines.append(f"dealer_day_baseproduct_rows: {processed_base_rows}")
    report_lines.append(f"dealer_day_category_rows: {processed_cat_rows}")
    report_lines.append(f"dealer_day_subbrand_rows: {processed_sb_rows}")
    report_lines.append("")

    report_lines.append("6) RAW VS PROCESSED AT dealer_id + invoice_date + channel_id")
    report_lines.append(f"raw_group_count: {raw_group_count}")
    report_lines.append(f"processed_group_count: {processed_group_count}")
    report_lines.append(f"mismatch_count: {mismatch_count}")
    report_lines.append(f"mismatch_max_abs_diff: {mismatch_max_abs_diff}")
    report_lines.append(f"mismatch_sum_abs_diff: {mismatch_sum_abs_diff}")
    report_lines.append("")

    report_lines.append("7) OUTPUT FILES")
    report_lines.append(f"report_file: {out_report}")
    report_lines.append(f"failed_date_samples_file: {out_failed_dates if failed_date_total > 0 else 'not written'}")
    report_lines.append(f"duplicate_product_skus_file: {out_duplicate_skus if duplicate_sku_keys > 0 else 'not written'}")
    report_lines.append(f"unmatched_sales_skus_file: {out_unmatched_skus if join_unmatched_rows > 0 else 'not written'}")
    report_lines.append(f"raw_vs_processed_mismatch_file: {out_mismatch if mismatch_count and mismatch_count > 0 else 'not written'}")

    report_text = "\n".join(report_lines)
    out_report.write_text(report_text, encoding="utf-8")

    print(report_text)
    print("\nSaved report to:", out_report)


if __name__ == "__main__":
    build_healthcheck()