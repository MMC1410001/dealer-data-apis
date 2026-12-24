"""
Report duplicate rows in data/raw/sales.parquet (or another path), and optionally
write a deduplicated copy (same keys as ``sales_merging.DEDUPE_KEYS`` by default).

Default natural key: dealer_code, invoice, lineitem, sku_no.
Override with --keys col1 col2 ...

Usage (repo root):

  # Report only
  python scripts/check_sales_parquet_duplicates.py

  # Write deduped file (keeps last row per key, by current row order)
  python scripts/check_sales_parquet_duplicates.py --dedupe-out data/raw/sales_deduped.parquet

  # Replace input in place (backs up original to .bak beside the file)
  python scripts/check_sales_parquet_duplicates.py --in-place

  python scripts/check_sales_parquet_duplicates.py --path data/raw/sales.parquet \\
      --keys dealer_code invoice lineitem sku_no invoice_date --dedupe-out out.parquet
"""

from __future__ import annotations

import argparse
import os
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--path",
        type=Path,
        default=ROOT / "data" / "raw" / "sales.parquet",
        help="Path to sales parquet",
    )
    ap.add_argument(
        "--keys",
        nargs="+",
        default=["dealer_code", "invoice", "lineitem", "sku_no"],
        help="Columns that together should be unique per row",
    )
    ap.add_argument("--top", type=int, default=30, help="Max duplicate key groups to print")
    ap.add_argument(
        "--dedupe-out",
        type=Path,
        default=None,
        help="Write deduplicated parquet to this path (pandas; file must fit in RAM)",
    )
    ap.add_argument(
        "--in-place",
        action="store_true",
        help="Dedupe and overwrite --path (saves backup as <path>.bak before replace)",
    )
    args = ap.parse_args()

    if args.dedupe_out and args.in_place:
        raise SystemExit("Use either --dedupe-out or --in-place, not both.")

    p = args.path.resolve()
    if not p.is_file():
        raise SystemExit(f"File not found: {p}")

    import duckdb

    con = duckdb.connect()
    keys = list(args.keys)
    key_list = ", ".join(keys)

    desc = con.execute(f"DESCRIBE SELECT * FROM read_parquet('{p.as_posix()}')").fetchall()
    have = {row[0] for row in desc}
    missing = [k for k in keys if k not in have]
    if missing:
        raise SystemExit(f"Parquet missing key columns {missing}. Available: {sorted(have)}")

    total = con.execute(f"SELECT COUNT(*) FROM read_parquet('{p.as_posix()}')").fetchone()[0]
    distinct = con.execute(
        f"""
        SELECT COUNT(*) FROM (
          SELECT DISTINCT {key_list}
          FROM read_parquet('{p.as_posix()}')
        ) AS t
        """
    ).fetchone()[0]
    dup_rows = int(total) - int(distinct)

    print(f"File:     {p}")
    print(f"Rows:     {int(total):,}")
    print(f"Distinct: {int(distinct):,}  (on keys: {keys})")
    print(f"Extra duplicate rows (total - distinct): {dup_rows:,}")

    if dup_rows > 0:
        print(f"\nTop {args.top} key groups with count > 1:")
        gb = ", ".join(keys)
        q = f"""
        SELECT {key_list}, COUNT(*) AS n
        FROM read_parquet('{p.as_posix()}')
        GROUP BY {gb}
        HAVING COUNT(*) > 1
        ORDER BY n DESC
        LIMIT {int(args.top)}
        """
        for r in con.execute(q).fetchall():
            print(r)
    else:
        print("\nOK: no duplicate key groups at this granularity.")

    if not args.dedupe_out and not args.in_place:
        return

    # Dedupe with pandas (keep='last' using row order = order in file read).
    import pandas as pd

    print("\n" + "=" * 80)
    print("DEDUPE (pandas, keep='last' by row order)")
    print("=" * 80)
    try:
        df = pd.read_parquet(p, engine="pyarrow")
    except Exception:
        df = pd.read_parquet(p)
    before = len(df)
    df = df.drop_duplicates(subset=keys, keep="last", ignore_index=True)
    after = len(df)
    print(f"Rows: {before:,} -> {after:,}  (removed {before - after:,})")

    if args.in_place:
        bak = p.with_suffix(p.suffix + ".bak")
        print(f"Backup: {bak}")
        shutil.copy2(p, bak)
        tmp = p.with_suffix(".parquet.dedupe_tmp")
        df.to_parquet(tmp, index=False, engine="pyarrow", compression="snappy")
        os.replace(tmp, p)
        print(f"Wrote in-place: {p}")
    else:
        out = args.dedupe_out.resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(out, index=False, engine="pyarrow", compression="snappy")
        print(f"Wrote: {out}")


if __name__ == "__main__":
    main()
