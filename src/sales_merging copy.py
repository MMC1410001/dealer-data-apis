from __future__ import annotations

import os
import re
import sys
import shutil
from pathlib import Path
from typing import Iterable, Optional, Tuple

import pandas as pd
from pandas.api.types import is_datetime64_any_dtype, is_object_dtype


# =============================================================================
# CONFIG
# =============================================================================
BASE_DIR = Path(__file__).resolve().parents[1]

SALES_PARQUET_PATH = BASE_DIR / "data" / "raw" / "sales.parquet"
NEW_SALES_DIR = BASE_DIR / "data" / "raw" / "new_sales"

DATE_COL = "invoice_date"
DROP_START = None
DROP_END = None

BACKUP_PATH = BASE_DIR / "data" / "raw" / "sales.backup_before_merge.parquet"
OUTPUT_PATH = SALES_PARQUET_PATH

# Set SALES_MERGE_SKIP_BACKUP=1 to skip copying the huge parquet before overwrite (faster, riskier).
SKIP_BACKUP = os.environ.get("SALES_MERGE_SKIP_BACKUP", "").strip() in ("1", "true", "yes")

COLUMN_ALIAS_MAP = {
    "state_name": "state_1",
}

# After concat, drop rows that share the same business key (keeps last row).
# Helps when the same Excel batch is merged more than once. Set to None to disable.
# If your grain differs, change keys (e.g. add invoice_date).
DEDUPE_KEYS: Optional[Tuple[str, ...]] = (
    "dealer_code",
    "invoice",
    "lineitem",
    "sku_no",
    "gsr",
    "final_sales_vol"
)


def _maybe_dedupe_sales(df: pd.DataFrame, keys: Optional[Tuple[str, ...]]) -> pd.DataFrame:
    if not keys:
        return df
    missing = [k for k in keys if k not in df.columns]
    if missing:
        print(f"\nWARNING: dedupe skipped; missing columns: {missing}")
        return df
    before = len(df)
    out = df.drop_duplicates(subset=list(keys), keep="last").copy()
    removed = before - len(out)
    print("\n" + "=" * 80)
    print("DEDUPE (post-concat)")
    print("=" * 80)
    print(f"Keys: {keys}")
    if removed:
        print(f"Removed {removed:,} duplicate rows  ({before:,} -> {len(out):,})")
    else:
        print("No duplicate key groups at this granularity.")
    return out


# =============================================================================
# HEADER NORMALIZATION
# =============================================================================
def normalize_column_name(col: str) -> str:
    col = str(col).strip().lower()
    col = col.replace("&", " and ")
    col = re.sub(r"[%]", " pct ", col)
    col = re.sub(r"[()/\-]+", " ", col)
    col = re.sub(r"[^a-z0-9]+", "_", col)
    col = re.sub(r"_+", "_", col).strip("_")
    return col


def normalize_columns(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    normalized_cols = [normalize_column_name(c) for c in df.columns]
    normalized_cols = [COLUMN_ALIAS_MAP.get(c, c) for c in normalized_cols]

    if len(normalized_cols) != len(set(normalized_cols)):
        duplicates = pd.Series(normalized_cols).value_counts()
        dupes = duplicates[duplicates > 1].index.tolist()
        raise ValueError(
            "Column normalization created duplicate column names. "
            f"Duplicates after normalization: {dupes}"
        )

    df.columns = normalized_cols
    return df


# =============================================================================
# IO
# =============================================================================
def load_parquet(path: Path) -> pd.DataFrame:
    if not path.exists():
        raise FileNotFoundError(f"Parquet file not found: {path}")
    try:
        return pd.read_parquet(path, engine="pyarrow")
    except Exception:
        return pd.read_parquet(path)


def _read_excel_one(path: Path) -> pd.DataFrame:
    """Use calamine when installed (much faster than openpyxl on large xlsx)."""
    try:
        return pd.read_excel(path, engine="calamine")
    except Exception:
        return pd.read_excel(path)


def load_excel_files(paths: Iterable[Path]) -> pd.DataFrame:
    frames: list[pd.DataFrame] = []

    for path in paths:
        print(f"Reading Excel: {path}")
        df = _read_excel_one(path)
        df = normalize_columns(df)
        df["__source_file"] = path.name
        frames.append(df)

    if not frames:
        raise FileNotFoundError(f"No Excel files found in: {NEW_SALES_DIR}")

    return pd.concat(frames, ignore_index=True)


# =============================================================================
# SCHEMA CHECK
# =============================================================================
def compare_columns(parquet_df: pd.DataFrame, excel_df: pd.DataFrame) -> None:
    parquet_cols = list(parquet_df.columns)
    excel_cols = [c for c in excel_df.columns if c != "__source_file"]

    parquet_set = set(parquet_cols)
    excel_set = set(excel_cols)

    missing_in_excel = sorted(parquet_set - excel_set)
    extra_in_excel = sorted(excel_set - parquet_set)

    print("\n" + "=" * 80)
    print("SCHEMA CHECK")
    print("=" * 80)
    print(f"Parquet columns ({len(parquet_cols)}): {parquet_cols}")
    print(f"Excel columns   ({len(excel_cols)}): {excel_cols}")

    if not missing_in_excel and not extra_in_excel:
        print("\n✅ Column names match after normalization.")
        return

    print("\n❌ Column mismatch detected.")
    if missing_in_excel:
        print(f"\nColumns present in parquet but missing in Excel:\n{missing_in_excel}")
    if extra_in_excel:
        print(f"\nColumns present in Excel but not in parquet:\n{extra_in_excel}")

    raise ValueError("Schema mismatch. Fix column names before merge.")


# =============================================================================
# DATE PARSING
# =============================================================================
def parse_mixed_dates(series: pd.Series) -> pd.Series:
    """
    Robust multi-format parser for:
    - Excel serial dates
    - YYYY-MM-DD
    - DD-MM-YYYY
    - DD/MM/YYYY
    - YYYY/MM/DD
    - DD.MM.YYYY
    - YYYYMMDD
    - timestamps with time
    """
    s = series.copy()

    # Fast path: already datetime (typical for existing sales.parquet) — avoid string round-trip.
    if is_datetime64_any_dtype(s):
        out = pd.to_datetime(s, errors="coerce", utc=False)
        if out.notna().mean() >= 0.99:
            return pd.to_datetime(out.dt.normalize(), errors="coerce")

    # Preserve original values as stripped strings
    s_str = s.astype("string").str.strip()

    parsed = pd.Series(pd.NaT, index=s.index, dtype="datetime64[ns]")

    # 1) Excel serial numbers
    numeric = pd.to_numeric(s_str, errors="coerce")
    excel_mask = numeric.notna() & numeric.between(20000, 60000)
    if excel_mask.any():
        parsed.loc[excel_mask] = pd.to_datetime(
            numeric.loc[excel_mask],
            unit="D",
            origin="1899-12-30",
            errors="coerce",
        )

    # 2) YYYYMMDD exactly 8 digits
    remaining = parsed.isna()
    mask_yyyymmdd = remaining & s_str.str.fullmatch(r"\d{8}", na=False)
    if mask_yyyymmdd.any():
        parsed.loc[mask_yyyymmdd] = pd.to_datetime(
            s_str.loc[mask_yyyymmdd],
            format="%Y%m%d",
            errors="coerce",
        )

    # 3) DD.MM.YYYY
    remaining = parsed.isna()
    mask_dot = remaining & s_str.str.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{4}", na=False)
    if mask_dot.any():
        parsed.loc[mask_dot] = pd.to_datetime(
            s_str.loc[mask_dot],
            format="%d.%m.%Y",
            errors="coerce",
        )

    # 4) ISO / general year-first
    remaining = parsed.isna()
    if remaining.any():
        parsed.loc[remaining] = pd.to_datetime(
            s_str.loc[remaining],
            errors="coerce",
            yearfirst=True,
        )

    # 5) day-first fallback
    remaining = parsed.isna()
    if remaining.any():
        parsed.loc[remaining] = pd.to_datetime(
            s_str.loc[remaining],
            errors="coerce",
            dayfirst=True,
        )

    # Normalize to date only
    parsed = pd.to_datetime(parsed.dt.date, errors="coerce")

    return parsed


def coerce_invoice_date(df: pd.DataFrame, date_col: str, label: str) -> pd.DataFrame:
    df = df.copy()

    if date_col not in df.columns:
        raise KeyError(f"Required date column not found: '{date_col}'")

    raw = df[date_col].copy()
    # Parquet hot path: skip work if already normalized datetimes.
    if is_datetime64_any_dtype(raw) and raw.notna().mean() >= 0.99:
        df[date_col] = pd.to_datetime(raw, errors="coerce").dt.normalize()
        print("\n" + "=" * 80)
        print(f"DATE PARSE CHECK: {label} (fast path: already datetime)")
        print("=" * 80)
        print(f"Total rows: {len(df):,}  (skipped mixed-format re-parse)")
        return df

    df[date_col] = parse_mixed_dates(df[date_col])

    failed = int(df[date_col].isna().sum())
    total = len(df)

    print("\n" + "=" * 80)
    print(f"DATE PARSE CHECK: {label}")
    print("=" * 80)
    print(f"Total rows:        {total:,}")
    print(f"Parsed dates:      {total - failed:,}")
    print(f"Failed to parse:   {failed:,}")

    if failed > 0:
        bad = raw[df[date_col].isna()].astype("string").dropna().head(20).tolist()
        print("\nSample raw failed date values:")
        for x in bad:
            print(f" - {x}")

    parsed_non_null = df[date_col].dropna()
    if not parsed_non_null.empty:
        print(f"\nMin parsed date:    {parsed_non_null.min()}")
        print(f"Max parsed date:    {parsed_non_null.max()}")

    return df


# =============================================================================
# TYPE CLEANUP
# =============================================================================
def make_columns_parquet_safe(df: pd.DataFrame, date_col: str) -> pd.DataFrame:
    """
    - Keep ``invoice_date`` as datetime64[ns].
    - Cast only object / string-like columns to pandas StringDtype (slow path avoided
      for millions of int/float cells).
    """
    df = df.copy()

    for col in df.columns:
        if col == date_col:
            df[col] = pd.to_datetime(df[col], errors="coerce")
            continue
        ser = df[col]
        if (
            is_object_dtype(ser)
            or ser.dtype == "string"
            or isinstance(ser.dtype, pd.CategoricalDtype)
        ):
            df[col] = ser.astype("string")

    return df


# =============================================================================
# MAIN
# =============================================================================
def main() -> None:
    print("=" * 80)
    print("Sales merge started")
    print("=" * 80)

    excel_paths = sorted(NEW_SALES_DIR.glob("*.xlsx"))
    if len(excel_paths) == 0:
        raise FileNotFoundError(f"No Excel files found in: {NEW_SALES_DIR}")

    print(f"Found {len(excel_paths)} Excel file(s).")
    for p in excel_paths:
        print(f" - {p.name}")

    # Load
    sales_df = load_parquet(SALES_PARQUET_PATH)
    # sales_df = normalize_columns(sales_df)

    new_sales_df = load_excel_files(excel_paths)

    # Schema check
    compare_columns(sales_df, new_sales_df)

    # Match exact parquet order
    new_sales_df = new_sales_df[[c for c in sales_df.columns]]

    # Parse dates
    # sales_df = coerce_invoice_date(sales_df, DATE_COL, "existing parquet")
    new_sales_df = coerce_invoice_date(new_sales_df, DATE_COL, "new excel files")

    print("\n" + "=" * 80)
    print("ROW COUNTS BEFORE MERGE")
    print("=" * 80)
    print(f"Existing parquet rows: {len(sales_df):,}")
    print(f"New Excel rows:        {len(new_sales_df):,}")

    # Remove Jan 1 to Jan 19 2026 from existing parquet
    if DROP_START and DROP_END:
        drop_mask = sales_df[DATE_COL].between(DROP_START, DROP_END, inclusive="both")
        dropped_rows = int(drop_mask.sum())
        filtered_sales_df = sales_df.loc[~drop_mask].copy()
        print("\n" + "=" * 80)
        print("DATE SLICE REMOVAL")
        print("=" * 80)
        print(f"Removing rows from parquet where {DATE_COL} is between {DROP_START.date()} and {DROP_END.date()}")
        print(f"Rows removed: {dropped_rows:,}")
        print(f"Remaining parquet rows: {len(filtered_sales_df):,}")
        
    else:
        filtered_sales_df = sales_df

    # Combine (copy=False avoids one full copy when pandas supports it)
    try:
        final_df = pd.concat(
            [filtered_sales_df, new_sales_df],
            ignore_index=True,
            copy=False,
        )
    except TypeError:
        final_df = pd.concat([filtered_sales_df, new_sales_df], ignore_index=True)

    print("Checking for duplicated rows")
    final_df = _maybe_dedupe_sales(final_df, DEDUPE_KEYS)

    # Make all non-date columns safe for parquet
    final_df = make_columns_parquet_safe(final_df, DATE_COL)

    print("\n" + "=" * 80)
    print("FINAL COUNTS")
    print("=" * 80)
    print(f"Final row count: {len(final_df):,}")

    # Backup original parquet by copying file (optional skip for speed).
    if SKIP_BACKUP:
        print(f"\nSkipping backup (SALES_MERGE_SKIP_BACKUP=1).")
    else:
        print(f"\nCopying backup to: {BACKUP_PATH}")
        shutil.copy2(SALES_PARQUET_PATH, BACKUP_PATH)

    # Write merged parquet (snappy is faster to write than zstd for this workload).
    print(f"Writing merged parquet to: {OUTPUT_PATH}")
    final_df.to_parquet(
        OUTPUT_PATH,
        index=False,
        engine="pyarrow",
        compression="snappy",
    )

    print("\n✅ Merge complete.")
    print(f"Backup saved at: {BACKUP_PATH}")
    print(f"Updated parquet saved at: {OUTPUT_PATH}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"\nERROR: {e}", file=sys.stderr)
        raise