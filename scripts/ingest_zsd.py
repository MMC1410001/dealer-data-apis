"""
ingest_zsd.py

Append a new ZSD Excel/CSV file to data/raw/sales.parquet.
Only rows with invoice_date strictly after the current max date in
sales.parquet are inserted — so running this twice with the same file
is safe and inserts nothing the second time.

Usage:
    python scripts/ingest_zsd.py data/raw/incoming/ZSD_20250701.xlsx
    python scripts/ingest_zsd.py data/raw/incoming/ZSD_20250701.csv

Notes:
    - ZSD file must have the same column names as previous ZSD files.
    - If sales.parquet does not exist yet, the full ZSD file is written as-is.
    - The merge is atomic: writes to a .tmp file first, then renames, so a
      crash mid-run never corrupts the existing parquet.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv
load_dotenv(ROOT / ".env")

import duckdb
import pandas as pd

from src.config import Paths, Cols


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python scripts/ingest_zsd.py <path_to_zsd_file>")
        sys.exit(1)

    zsd_path = Path(sys.argv[1])
    if not zsd_path.exists():
        print(f"ERROR: File not found: {zsd_path}")
        sys.exit(1)

    paths = Paths()
    cols = Cols()
    sales_parquet = ROOT / paths.RAW_SALES_PARQUET

    print("=" * 60)
    print(f"ZSD ingest: {zsd_path.name}")
    print("=" * 60)

    # ── 1. Find current max date in sales.parquet ──────────────────
    con = duckdb.connect()
    current_max = None

    if sales_parquet.exists():
        row = con.execute(
            f"SELECT MAX(CAST({cols.INVOICE_DATE} AS DATE)) "
            f"FROM read_parquet('{sales_parquet.as_posix()}')"
        ).fetchone()
        current_max = row[0] if row else None
        total_existing = con.execute(
            f"SELECT COUNT(*) FROM read_parquet('{sales_parquet.as_posix()}')"
        ).fetchone()[0]
        print(f"Existing sales.parquet : {total_existing:,} rows, max date = {current_max}")
    else:
        print("sales.parquet does not exist — will create from scratch")
        sales_parquet.parent.mkdir(parents=True, exist_ok=True)

    # ── 2. Read ZSD file into pandas ──────────────────────────────
    t0 = time.time()
    ext = zsd_path.suffix.lower()
    print(f"\nReading {zsd_path.name} ...", end="", flush=True)

    if ext in (".xlsx", ".xls"):
        df = pd.read_excel(zsd_path, dtype=str)
    elif ext == ".csv":
        df = pd.read_csv(zsd_path, dtype=str, low_memory=False)
    else:
        print(f"\nERROR: Unsupported file type '{ext}'. Use .xlsx, .xls, or .csv")
        sys.exit(1)

    df.columns = df.columns.str.strip()
    print(f" {len(df):,} rows ({time.time() - t0:.1f}s)")

    # ── 3. Filter to new dates only ───────────────────────────────
    if cols.INVOICE_DATE not in df.columns:
        print(f"\nERROR: Column '{cols.INVOICE_DATE}' not found in ZSD file.")
        print(f"Available columns: {list(df.columns)}")
        sys.exit(1)

    df[cols.INVOICE_DATE] = pd.to_datetime(df[cols.INVOICE_DATE], errors="coerce", dayfirst=True)
    df = df.dropna(subset=[cols.INVOICE_DATE])

    if current_max is not None:
        df = df[df[cols.INVOICE_DATE].dt.date > current_max]

    new_rows = len(df)
    if new_rows == 0:
        print(f"\nNothing to append — all rows already present (max date: {current_max})")
        return

    new_min = df[cols.INVOICE_DATE].min().date()
    new_max = df[cols.INVOICE_DATE].max().date()
    print(f"New rows to append     : {new_rows:,}  ({new_min} → {new_max})")

    # ── 4. Merge existing parquet + new rows ──────────────────────
    # Write new rows to a temp parquet, then merge via DuckDB.
    # DuckDB UNION ALL BY NAME matches columns by name (not position),
    # which handles minor column-order differences between files safely.
    tmp_new = sales_parquet.with_suffix(".new.parquet")
    tmp_merged = sales_parquet.with_suffix(".tmp.parquet")

    print("\nMerging into sales.parquet ...", end="", flush=True)
    t1 = time.time()

    con.register("new_df", df)
    con.execute(
        f"COPY (SELECT * FROM new_df) "
        f"TO '{tmp_new.as_posix()}' (FORMAT parquet, COMPRESSION zstd)"
    )

    if sales_parquet.exists():
        con.execute(f"""
            COPY (
                SELECT * FROM read_parquet('{sales_parquet.as_posix()}')
                UNION ALL BY NAME
                SELECT * FROM read_parquet('{tmp_new.as_posix()}')
            ) TO '{tmp_merged.as_posix()}' (FORMAT parquet, COMPRESSION zstd)
        """)
    else:
        tmp_new.rename(tmp_merged)

    # Atomic replace
    tmp_merged.replace(sales_parquet)
    if tmp_new.exists():
        tmp_new.unlink()

    # ── 5. Verify ─────────────────────────────────────────────────
    final_count = con.execute(
        f"SELECT COUNT(*) FROM read_parquet('{sales_parquet.as_posix()}')"
    ).fetchone()[0]
    final_max = con.execute(
        f"SELECT MAX(CAST({cols.INVOICE_DATE} AS DATE)) "
        f"FROM read_parquet('{sales_parquet.as_posix()}')"
    ).fetchone()[0]
    con.close()

    print(f" done ({time.time() - t1:.1f}s)")
    print(f"\nsales.parquet now has {final_count:,} rows, max date = {final_max}")
    print("\nNext step: python -m src.build_processed --force")


if __name__ == "__main__":
    main()
