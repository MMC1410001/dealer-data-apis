"""
Merge daily sales Excel files into one cleaned batch file.

Reads all ``.xlsx`` under ``data/raw/new_sales/daily/``, then:
  - aligns columns to ``sales.parquet`` schema
  - drops rows missing ``dealer_code`` or ``invoice_date``
  - dedupes on ``sales_merging.DEDUPE_KEYS`` (keeps last)

Usage (repo root)::

    python scripts/merge_daily_sales.py
    python scripts/merge_daily_sales.py --out-file-name May_merged
    python scripts/merge_daily_sales.py --out data/raw/new_sales/May_merged.xlsx
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.sales_merging import (  # noqa: E402
    DAILY_SALES_DIR,
    SALES_PARQUET_PATH,
    merge_daily_sales_excels,
    resolve_merged_excel_output_path,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Merge daily sales Excels into one deduped file.")
    parser.add_argument(
        "--input",
        type=Path,
        default=DAILY_SALES_DIR,
        help="Directory containing daily .xlsx files (searched recursively).",
    )
    parser.add_argument(
        "--out-file-name",
        dest="out_file_name",
        default=None,
        help="Output filename under data/raw/new_sales/ (e.g. May_merged). .xlsx added if omitted.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Full output .xlsx path (overrides --out-file-name).",
    )
    parser.add_argument(
        "--schema-parquet",
        type=Path,
        default=SALES_PARQUET_PATH,
        help="Parquet file used for column schema alignment.",
    )
    args = parser.parse_args()

    if args.out is not None and args.out_file_name:
        raise SystemExit("Use either --out or --out-file-name, not both.")

    output_path = resolve_merged_excel_output_path(args.out_file_name, args.out)

    merge_daily_sales_excels(
        input_dir=args.input.resolve(),
        output_path=output_path.resolve(),
        schema_parquet=args.schema_parquet.resolve(),
    )


if __name__ == "__main__":
    main()
