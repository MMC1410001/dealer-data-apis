"""
sync_to_postgres.py

Incremental sync: push newly built processed parquets into Postgres.

Run this AFTER build_processed.py finishes.

How it works:
  1. Reads the current MAX(invoice_date) from Postgres
  2. Deletes rows >= (pg_max - lookback_days) from all 4 tables
  3. Re-inserts from parquets for that date range
  4. Bumps Redis cache version so stale responses expire

Why DELETE + re-INSERT instead of plain append:
  Raw sales data can contain late-arriving or corrected entries for recent dates.
  Deleting and re-aggregating those dates ensures aggregation totals are correct.

Usage:
    python scripts/sync_to_postgres.py                   # default: re-sync last 1 day
    python scripts/sync_to_postgres.py --lookback-days 7 # re-sync last 7 days (corrections)
    python scripts/sync_to_postgres.py --full-replace    # TRUNCATE + full reload
    python scripts/sync_to_postgres.py --no-cache-bump   # skip Redis bump
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv
load_dotenv(ROOT / ".env")

import duckdb
import psycopg2

PG_HOST = os.getenv("PG_HOST", "203.0.113.10")
PG_PORT = os.getenv("PG_PORT", "5434")
PG_DB   = os.getenv("PG_DB",   "dealer_api")
PG_USER = os.getenv("PG_USER", "dealer_user")
PG_PASS = os.getenv("PG_PASSWORD", "ChangeMe123!")

REDIS_HOST = os.getenv("REDIS_HOST", "dev-dealer-api-redis")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))

PROCESSED_DIR = ROOT / "data" / "processed"

TABLES = [
    ("dealer_day_baseproduct", PROCESSED_DIR / "dealer_day_baseproduct.parquet"),
    ("dealer_day_category",    PROCESSED_DIR / "dealer_day_category.parquet"),
    ("dealer_day_channel",     PROCESSED_DIR / "dealer_day_channel.parquet"),
    ("dealer_day_subbrand",    PROCESSED_DIR / "dealer_day_subbrand.parquet"),
]


# ── helpers ──────────────────────────────────────────────────────────────────

def _pg_connect():
    return psycopg2.connect(
        host=PG_HOST, port=int(PG_PORT), dbname=PG_DB, user=PG_USER, password=PG_PASS
    )


def _pg_attach_str() -> str:
    return f"host={PG_HOST} port={PG_PORT} dbname={PG_DB} user={PG_USER} password={PG_PASS}"


def get_pg_max_date() -> date | None:
    conn = _pg_connect()
    cur = conn.cursor()
    cur.execute("SELECT MAX(invoice_date) FROM dealer_day_channel")
    row = cur.fetchone()
    cur.close()
    conn.close()
    return row[0] if row and row[0] else None


def get_parquet_min_date() -> date:
    con = duckdb.connect()
    path = (PROCESSED_DIR / "dealer_day_channel.parquet").as_posix()
    row = con.execute(f"SELECT MIN(invoice_date) FROM read_parquet('{path}')").fetchone()
    con.close()
    return row[0]


def delete_from(sync_from: date) -> None:
    conn = _pg_connect()
    cur = conn.cursor()
    for table, _ in TABLES:
        cur.execute(f"DELETE FROM {table} WHERE invoice_date >= %s", (sync_from,))
        print(f"  {table}: {cur.rowcount:,} rows deleted")
    conn.commit()
    cur.close()
    conn.close()


def _copy_parquet_to_pg(
    cur,
    pg_conn,
    table: str,
    parquet_path: Path,
    where_clause: str = "",
) -> int:
    """Export parquet slice to a local temp CSV, stream into Postgres via COPY FROM STDIN."""
    import tempfile, os as _os

    con = duckdb.connect()
    path = parquet_path.as_posix()
    tmp = tempfile.NamedTemporaryFile(suffix=".csv", delete=False, mode="w", encoding="utf-8")
    tmp_path = tmp.name
    tmp.close()

    where_sql = f"WHERE {where_clause}" if where_clause else ""
    con.execute(f"""
        COPY (
            SELECT * FROM read_parquet('{path}')
            {where_sql}
            ORDER BY dealer_id, invoice_date
        ) TO '{tmp_path}' (FORMAT CSV, HEADER FALSE, NULL '')
    """)
    con.close()

    with open(tmp_path, "r", encoding="utf-8") as f:
        cur.copy_expert(f"COPY {table} FROM STDIN WITH CSV NULL ''", f)
    pg_conn.commit()
    _os.unlink(tmp_path)

    cur.execute(f"SELECT COUNT(*) FROM {table}")
    return cur.fetchone()[0]


def insert_from_parquets(after_date: date | None) -> None:
    """Insert rows from parquets where invoice_date > after_date.
    If after_date is None (Postgres is empty), inserts everything."""
    conn = _pg_connect()
    cur = conn.cursor()
    where = f"invoice_date > DATE '{after_date}'" if after_date else ""
    for table, parquet_path in TABLES:
        t0 = time.time()
        print(f"  {table} ... ", end="", flush=True)
        n = _copy_parquet_to_pg(cur, conn, table, parquet_path, where)
        print(f"{n:,} rows in {time.time() - t0:.1f}s")
    cur.close()
    conn.close()


def truncate_and_reload() -> None:
    conn = _pg_connect()
    cur = conn.cursor()
    for table, _ in TABLES:
        cur.execute(f"TRUNCATE {table}")
    conn.commit()

    for table, parquet_path in TABLES:
        t0 = time.time()
        print(f"  {table} ... ", end="", flush=True)
        n = _copy_parquet_to_pg(cur, conn, table, parquet_path)
        print(f"{n:,} rows in {time.time() - t0:.1f}s")

    cur.close()
    conn.close()


async def _bump_redis() -> None:
    import redis.asyncio as aioredis
    r = aioredis.Redis(host=REDIS_HOST, port=REDIS_PORT, db=0, decode_responses=True)
    version = date.today().strftime("%Y%m%d")
    try:
        await r.set("dealer_api:cache_version", version)
        print(f"  Cache version set to {version}")
    finally:
        await r.aclose()


# ── main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--full-replace", action="store_true",
        help="TRUNCATE all 4 tables and reload everything from parquets.",
    )
    ap.add_argument(
        "--no-cache-bump", action="store_true",
        help="Skip Redis cache version bump.",
    )
    args = ap.parse_args()

    print("=" * 70)
    print("Parquet -> Postgres incremental sync")
    print(f"Target: {PG_USER}@{PG_HOST}:{PG_PORT}/{PG_DB}")
    print("=" * 70)

    missing = [str(p) for _, p in TABLES if not p.exists()]
    if missing:
        print(f"\nERROR: parquet files not found:\n  " + "\n  ".join(missing))
        print("Run build_processed.py first.")
        sys.exit(1)

    if args.full_replace:
        print("\nMode: FULL REPLACE (TRUNCATE + reload)")
        truncate_and_reload()
    else:
        pg_max = get_pg_max_date()
        print(f"\nPostgres max invoice_date : {pg_max or 'empty (will load all)'}")
        print(f"Mode: append-only  (inserting rows with invoice_date > {pg_max})")
        print("\nInserting new rows from parquets ...")
        insert_from_parquets(pg_max)

    if not args.no_cache_bump:
        print("\nBumping Redis cache version ...")
        try:
            asyncio.run(_bump_redis())
        except Exception as exc:
            print(f"  Warning: Redis bump failed ({exc}) — old keys expire via TTL")

    print("\n" + "=" * 70)
    print("Sync complete.")
    print("=" * 70)


if __name__ == "__main__":
    main()
