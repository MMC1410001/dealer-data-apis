"""
Normalize mixed sales.parquet cell representations and deduplicate on business keys.

Fixes duplicates missed when the same logical row is stored with different string forms,
e.g. invoice ``1153956131.0`` vs ``1153956131``, lineitem ``100.0`` vs ``100``.

Uses DuckDB streaming (no full pandas load). Default dedupe keys match ``sales_merging.DEDUPE_KEYS``.

Usage (repo root)::

    # Report only
    python scripts/normalize_and_dedupe_sales_parquet.py --dry-run

    # Write cleaned copy
    python scripts/normalize_and_dedupe_sales_parquet.py --out data/raw/sales_clean.parquet

    # Replace sales.parquet in place (creates .bak backup first)
    python scripts/normalize_and_dedupe_sales_parquet.py --in-place
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.sales_merging import (  # noqa: E402
    DATE_COL,
    DEDUPE_KEYS,
    INTEGER_ID_COLS,
    NUMERIC_VALUE_COLS,
    PRESERVE_ZERO_ID_COLS,
    _sql_norm_dedupe_key,
    _sql_norm_integer_col,
    _sql_norm_numeric_col,
    _sql_norm_preserve_zero_col,
)

DEFAULT_PATH = ROOT / "data" / "raw" / "sales.parquet"


def _sql_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _sql_norm_text_col(col: str) -> str:
    raw = f"trim(cast({_sql_ident(col)} as varchar))"
    return f"""
    CASE
      WHEN {raw} IS NULL OR lower({raw}) IN ('', 'nan', 'none', 'null') THEN NULL
      ELSE {raw}
    END
    """


def _sql_norm_date_col(col: str) -> str:
    raw = f"cast({_sql_ident(col)} as varchar)"
    return f"""
    coalesce(
      try_cast({_sql_ident(col)} as timestamp),
      try_strptime({raw}, '%Y-%m-%d %H:%M:%S'),
      try_strptime({raw}, '%Y-%m-%d'),
      try_strptime({raw}, '%d-%m-%Y'),
      try_strptime({raw}, '%d/%m/%Y')
    )
    """


def _build_normalized_select(columns: list[str]) -> str:
    parts: list[str] = []
    for col in columns:
        if col == DATE_COL:
            expr = _sql_norm_date_col(col)
        elif col in INTEGER_ID_COLS:
            expr = _sql_norm_integer_col(col)
        elif col in PRESERVE_ZERO_ID_COLS:
            expr = _sql_norm_preserve_zero_col(col)
        elif col in NUMERIC_VALUE_COLS:
            expr = _sql_norm_numeric_col(col)
        else:
            expr = _sql_norm_text_col(col)
        parts.append(f"{expr.strip()} AS {_sql_ident(col)}")
    return ",\n            ".join(parts)


def _count_stats(
    con: duckdb.DuckDBPyConnection,
    parquet_path: Path,
    keys: list[str],
    *,
    normalized: bool,
) -> dict[str, int]:
    p = parquet_path.as_posix()
    total = int(con.execute(f"SELECT COUNT(*) FROM read_parquet('{p}')").fetchone()[0])

    key_exprs = []
    for col in keys:
        if normalized:
            key_exprs.append(_sql_norm_dedupe_key(col))
        else:
            key_exprs.append(f"trim(cast({_sql_ident(col)} as varchar))")

    distinct = int(
        con.execute(
            f"""
            SELECT COUNT(*) FROM (
              SELECT DISTINCT {", ".join(key_exprs)}
              FROM read_parquet('{p}')
            ) t
            """
        ).fetchone()[0]
    )
    return {
        "total_rows": total,
        "distinct_keys": distinct,
        "duplicate_rows": total - distinct,
    }


def _top_duplicate_examples(
    con: duckdb.DuckDBPyConnection,
    parquet_path: Path,
    keys: list[str],
    limit: int = 10,
) -> list[tuple]:
    p = parquet_path.as_posix()
    key_select = []
    group_by = []
    for i, col in enumerate(keys):
        alias = f"k{i}"
        expr = _sql_norm_dedupe_key(col)
        key_select.append(f"{expr} AS {alias}")
        group_by.append(alias)

    q = f"""
    WITH keyed AS (
      SELECT {", ".join(key_select)}, COUNT(*) AS n
      FROM read_parquet('{p}')
      GROUP BY {", ".join(group_by)}
      HAVING COUNT(*) > 1
      ORDER BY n DESC
      LIMIT {int(limit)}
    )
    SELECT * FROM keyed
    """
    return list(con.execute(q).fetchall())


def run(
    path: Path,
    *,
    keys: tuple[str, ...],
    out: Path | None,
    in_place: bool,
    dry_run: bool,
    top: int,
) -> None:
    if in_place and out is not None:
        raise SystemExit("Use either --out or --in-place, not both.")
    if not path.is_file():
        raise SystemExit(f"File not found: {path}")

    con = duckdb.connect()
    columns = [row[0] for row in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{path.as_posix()}')").fetchall()]
    missing = [k for k in keys if k not in columns]
    if missing:
        raise SystemExit(f"Parquet missing dedupe key columns: {missing}")

    print("=" * 80)
    print("SALES PARQUET NORMALIZE + DEDUPE")
    print("=" * 80)
    print(f"Input:  {path}")
    print(f"Keys:   {keys}")

    before_raw = _count_stats(con, path, list(keys), normalized=False)
    before_norm = _count_stats(con, path, list(keys), normalized=True)
    removable = before_raw["total_rows"] - before_norm["distinct_keys"]

    print("\nBEFORE normalization (raw stored values)")
    print(f"  Rows:              {before_raw['total_rows']:,}")
    print(f"  Distinct keys:     {before_raw['distinct_keys']:,}")
    print(f"  Duplicate rows:    {before_raw['duplicate_rows']:,}")

    print("\nAFTER normalization (expected)")
    print(f"  Distinct keys:     {before_norm['distinct_keys']:,}")
    print(f"  Rows to remove:    {removable:,}")

    if before_raw["duplicate_rows"] > 0 or removable > before_raw["duplicate_rows"]:
        print(f"\nTop {top} duplicate key groups (raw values):")
        for row in _top_duplicate_examples(con, path, list(keys), limit=top):
            print(f"  {row}")

    if dry_run:
        print("\nDry run only — no file written.")
        return

    if not in_place and out is None:
        raise SystemExit("Specify --out <path>, --in-place, or --dry-run.")

    target = path if in_place else out
    assert target is not None
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".normalize_tmp")

    partition_exprs = [_sql_norm_dedupe_key(col) for col in keys]

    sql = f"""
    COPY (
      WITH numbered AS (
        SELECT *, row_number() OVER () AS __rn
        FROM read_parquet('{path.as_posix()}')
      ),
      normalized AS (
        SELECT
            {_build_normalized_select(columns)},
            __rn
        FROM numbered
      ),
      ranked AS (
        SELECT
          *,
          row_number() OVER (
            PARTITION BY {", ".join(partition_exprs)}
            ORDER BY __rn DESC
          ) AS __dup_rank
        FROM normalized
      )
      SELECT * EXCLUDE (__rn, __dup_rank)
      FROM ranked
      WHERE __dup_rank = 1
      ORDER BY __rn
    ) TO '{tmp.as_posix()}' (FORMAT PARQUET, COMPRESSION SNAPPY)
    """
    print("\nWriting normalized + deduped parquet...")
    con.execute(sql)

    after_rows = int(con.execute(f"SELECT COUNT(*) FROM read_parquet('{tmp.as_posix()}')").fetchone()[0])
    print(f"Output rows: {after_rows:,}  (removed {before_raw['total_rows'] - after_rows:,})")

    if in_place:
        bak = path.with_suffix(path.suffix + ".bak")
        print(f"Backup: {bak}")
        shutil.copy2(path, bak)
        os.replace(tmp, path)
        print(f"Updated in place: {path}")
    else:
        if tmp != target:
            os.replace(tmp, target)
        print(f"Wrote: {target}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Normalize dtypes and dedupe sales.parquet.")
    parser.add_argument("--path", type=Path, default=DEFAULT_PATH, help="Input sales parquet.")
    parser.add_argument(
        "--keys",
        nargs="+",
        default=list(DEDUPE_KEYS) if DEDUPE_KEYS else [],
        help="Dedupe key columns (default: sales_merging.DEDUPE_KEYS).",
    )
    parser.add_argument("--out", type=Path, default=None, help="Output parquet path.")
    parser.add_argument(
        "--in-place",
        action="store_true",
        help="Overwrite --path (backup saved as <path>.bak).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Report only; do not write.")
    parser.add_argument("--top", type=int, default=10, help="Duplicate examples to print.")
    args = parser.parse_args()

    if not args.keys:
        raise SystemExit("No dedupe keys configured.")

    run(
        args.path.resolve(),
        keys=tuple(args.keys),
        out=args.out.resolve() if args.out else None,
        in_place=args.in_place,
        dry_run=args.dry_run,
        top=args.top,
    )


if __name__ == "__main__":
    main()
