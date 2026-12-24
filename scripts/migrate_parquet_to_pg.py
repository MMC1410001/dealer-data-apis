"""
One-time migration: load 4 processed parquet files into PostgreSQL.

Usage:
    python scripts/migrate_parquet_to_pg.py

Requires OpenVPN connection to the dev server before running.
Reads PG_* env vars (or defaults below).
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv
load_dotenv(ROOT / ".env")

import duckdb

PG_HOST = os.getenv("PG_HOST", "203.0.113.10")
PG_PORT = os.getenv("PG_PORT", "5434")
PG_DB   = os.getenv("PG_DB",   "dealer_api")
PG_USER = os.getenv("PG_USER", "dealer_user")
PG_PASS = os.getenv("PG_PASSWORD", "ChangeMe123!")

PROCESSED_DIR = ROOT / "data" / "processed"

TABLES = {
    "dealer_day_baseproduct": PROCESSED_DIR / "dealer_day_baseproduct.parquet",
    "dealer_day_category":    PROCESSED_DIR / "dealer_day_category.parquet",
    "dealer_day_channel":     PROCESSED_DIR / "dealer_day_channel.parquet",
    "dealer_day_subbrand":    PROCESSED_DIR / "dealer_day_subbrand.parquet",
}

# DDL — mirrors build_processed.py output schema exactly.
CREATE_SQLS = {
    "dealer_day_baseproduct": """
        CREATE TABLE IF NOT EXISTS dealer_day_baseproduct (
            dealer_id       TEXT            NOT NULL,
            invoice_date    DATE            NOT NULL,
            channel_id      INTEGER,
            baseproduct_id  TEXT,
            baseproduct_name TEXT,
            category_code   TEXT,
            category_name   TEXT,
            subcategory_code TEXT,
            subcategory_name TEXT,
            subbrand_code   TEXT,
            subbrand_name   TEXT,
            value_sum       DOUBLE PRECISION,
            volume_sum      DOUBLE PRECISION
        );
    """,
    "dealer_day_category": """
        CREATE TABLE IF NOT EXISTS dealer_day_category (
            dealer_id        TEXT            NOT NULL,
            invoice_date     DATE            NOT NULL,
            channel_id       INTEGER,
            category_code    TEXT,
            category_name    TEXT,
            subcategory_code TEXT,
            subcategory_name TEXT,
            value_sum        DOUBLE PRECISION,
            volume_sum       DOUBLE PRECISION
        );
    """,
    "dealer_day_channel": """
        CREATE TABLE IF NOT EXISTS dealer_day_channel (
            dealer_id    TEXT            NOT NULL,
            invoice_date DATE            NOT NULL,
            channel_id   INTEGER,
            value_sum    DOUBLE PRECISION,
            volume_sum   DOUBLE PRECISION
        );
    """,
    "dealer_day_subbrand": """
        CREATE TABLE IF NOT EXISTS dealer_day_subbrand (
            dealer_id     TEXT            NOT NULL,
            invoice_date  DATE            NOT NULL,
            channel_id    INTEGER,
            subbrand_code TEXT,
            subbrand_name TEXT,
            value_sum     DOUBLE PRECISION,
            volume_sum    DOUBLE PRECISION
        );
    """,
}

INDEX_SQLS = [
    "CREATE INDEX IF NOT EXISTS idx_base_dealer ON dealer_day_baseproduct (dealer_id, invoice_date);",
    "CREATE INDEX IF NOT EXISTS idx_cat_dealer  ON dealer_day_category    (dealer_id, invoice_date);",
    "CREATE INDEX IF NOT EXISTS idx_ch_dealer   ON dealer_day_channel     (dealer_id, invoice_date);",
    "CREATE INDEX IF NOT EXISTS idx_sb_dealer   ON dealer_day_subbrand    (dealer_id, invoice_date);",
]


def _pg_attach_str() -> str:
    return f"host={PG_HOST} port={PG_PORT} dbname={PG_DB} user={PG_USER} password={PG_PASS}"


def main() -> None:
    print("=" * 70)
    print("Parquet -> PostgreSQL migration")
    print(f"Target: {PG_USER}@{PG_HOST}:{PG_PORT}/{PG_DB}")
    print("=" * 70)

    missing = [t for t, p in TABLES.items() if not p.exists()]
    if missing:
        print(f"\nERROR: missing parquet files: {missing}")
        print("Run build_processed.py first.")
        sys.exit(1)

    import psycopg2

    # Step 1: CREATE TABLE (psycopg2 only — DuckDB scanner can't run DDL)
    pg = psycopg2.connect(host=PG_HOST, port=int(PG_PORT), dbname=PG_DB, user=PG_USER, password=PG_PASS, connect_timeout=10)
    cur = pg.cursor()
    for table, ddl in CREATE_SQLS.items():
        print(f"DDL: {table} ... ", end="", flush=True)
        cur.execute(ddl)
        print("OK")
    pg.commit()
    cur.close()
    pg.close()
    print()

    # Step 2: Export parquets to CSV locally, then stream via COPY FROM STDIN.
    # Much faster than DuckDB postgres_scanner for remote Postgres: one continuous
    # TCP stream instead of many small batched inserts over VPN.
    import tempfile, csv as _csv
    con = duckdb.connect()

    pg = psycopg2.connect(host=PG_HOST, port=int(PG_PORT), dbname=PG_DB, user=PG_USER, password=PG_PASS)
    cur = pg.cursor()

    for table, parquet_path in TABLES.items():
        path = parquet_path.as_posix()
        print(f"\nLoading {table} from {parquet_path.name} ...")
        t0 = time.time()

        # Export to a temp CSV (local, fast)
        tmp = tempfile.NamedTemporaryFile(suffix=".csv", delete=False, mode="w", encoding="utf-8")
        tmp_path = tmp.name
        tmp.close()
        con.execute(f"""
            COPY (
                SELECT * FROM read_parquet('{path}')
                ORDER BY dealer_id, invoice_date
            ) TO '{tmp_path}' (FORMAT CSV, HEADER FALSE, NULL '')
        """)

        # Truncate then stream CSV into Postgres
        cur.execute(f"DELETE FROM {table}")
        with open(tmp_path, "r", encoding="utf-8") as f:
            cur.copy_expert(f"COPY {table} FROM STDIN WITH CSV NULL ''", f)
        pg.commit()

        import os as _os
        _os.unlink(tmp_path)

        cur.execute(f"SELECT COUNT(*) FROM {table}")
        row_count = cur.fetchone()[0]
        elapsed = time.time() - t0
        print(f"  {row_count:,} rows loaded in {elapsed:.1f}s")

    cur.close()
    pg.close()
    con.close()

    # Step 3: CREATE INDEX after data is loaded (much faster than indexing during insert)
    print()
    pg = psycopg2.connect(host=PG_HOST, port=int(PG_PORT), dbname=PG_DB, user=PG_USER, password=PG_PASS, connect_timeout=10)
    cur = pg.cursor()
    for idx_sql in INDEX_SQLS:
        print(f"Index: {idx_sql[:60]}... ", end="", flush=True)
        cur.execute(idx_sql)
        pg.commit()
        print("OK")
    cur.close()
    pg.close()

    print("\n" + "=" * 70)
    print("Migration complete.")
    print("\nNext steps:")
    print("  1. Verify row counts match parquet files")
    print("  2. Update .env with PG_* vars")
    print("  3. Restart API server")
    print("=" * 70)


if __name__ == "__main__":
    main()
