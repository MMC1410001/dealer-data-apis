from __future__ import annotations

import os
import re
import sys
import shutil
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

import duckdb
import pandas as pd
import pyarrow.parquet as pq
from pandas.api.types import is_datetime64_any_dtype, is_object_dtype


# =============================================================================
# CONFIG
# =============================================================================
BASE_DIR = Path(__file__).resolve().parents[1]

SALES_PARQUET_PATH = BASE_DIR / "data" / "raw" / "sales.parquet"
NEW_SALES_DIR = BASE_DIR / "data" / "raw" / "new_sales"
DAILY_SALES_DIR = NEW_SALES_DIR / "daily"
MERGED_DAILY_SALES_XLSX = NEW_SALES_DIR / "merged_daily_sales.xlsx"

DATE_COL = "invoice_date"
DROP_START = None
DROP_END = None

BACKUP_PATH = BASE_DIR / "data" / "raw" / "sales.backup_before_merge.parquet"
OUTPUT_PATH = SALES_PARQUET_PATH

# Set SALES_MERGE_SKIP_BACKUP=1 to skip copying the huge parquet before overwrite (faster, riskier).
SKIP_BACKUP = os.environ.get("SALES_MERGE_SKIP_BACKUP", "").strip() in ("1", "true", "yes")

# Default duckdb: merge + dedupe without loading the full existing parquet into pandas.
# Set SALES_MERGE_ENGINE=pandas to use the legacy in-memory concat + drop_duplicates path.
USE_DUCKDB_MERGE = os.environ.get("SALES_MERGE_ENGINE", "duckdb").strip().lower() != "pandas"

# DuckDB only: dedupe only parquet rows whose invoice_date falls in the new batch's
# min–max invoice_date (plus optional buffer). Rows outside that window pass through.
# Assumes duplicate keys (DEDUPE_KEYS) do not collide across disjoint date windows; set
# SALES_MERGE_DATE_WINDOW_DEDUPE=0 to force a full-file dedupe (slower, safest).
USE_DATE_WINDOW_DEDUPE = os.environ.get(
    "SALES_MERGE_DATE_WINDOW_DEDUPE", "1"
).strip().lower() not in ("0", "false", "no")

# Extra days added on each side of the new-file min/max invoice_date window (DuckDB only).
_DATE_WINDOW_BUF_DAYS = int(os.environ.get("SALES_MERGE_DATE_WINDOW_BUFFER_DAYS", "0") or "0")

COLUMN_ALIAS_MAP = {
    "state_name": "state_1",
    "territory_code": "territory",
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

# sku_no suffixes to drop when gsr=0 and final_sales_vol>0 (promo / non-revenue lines).
SKU_ZERO_GSR_BAD_SUFFIXES: Tuple[str, ...] = ("999", "990")

# Every DEDUPE_KEYS column is normalized before dedupe (see normalize_sales_dtypes / _sql_norm_dedupe_key).
INTEGER_ID_COLS: Tuple[str, ...] = (
    "dealer_code",
    "invoice",
    "lineitem",
    "sku_no",
    "distribution_channel_code",
)

PRESERVE_ZERO_ID_COLS: Tuple[str, ...] = ("sku_no",)

NUMERIC_VALUE_COLS: Tuple[str, ...] = (
    "gsr",
    "final_sales_vol",
    "sale_volume",
    "qty",
    "net_weight",
    "tax_rs",
    "total_value_rs",
    "value_sales",
    "inbill",
    "cash_discount",
    "net_value_before_tax_rs",
)


def _strip_trailing_float_zero(text: str) -> str:
    return re.sub(r"\.0+$", "", text.strip())


def _normalize_integer_id_value(value: object) -> Optional[str]:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, str):
        text = _strip_trailing_float_zero(value)
        if text == "" or text.lower() in {"nan", "none", "null"}:
            return None
    else:
        text = str(value).strip()
        text = _strip_trailing_float_zero(text)
    num = pd.to_numeric(text, errors="coerce")
    if pd.isna(num):
        return text
    if float(num).is_integer():
        return str(int(num))
    return text


def _normalize_preserve_zero_id_value(value: object) -> Optional[str]:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    text = str(value).strip()
    if text == "" or text.lower() in {"nan", "none", "null"}:
        return None
    return _strip_trailing_float_zero(text)


def _normalize_numeric_value(value: object) -> Optional[str]:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    text = str(value).strip().replace(",", "")
    if text == "" or text.lower() in {"nan", "none", "null"}:
        return None
    num = pd.to_numeric(text, errors="coerce")
    if pd.isna(num):
        return None
    return str(float(num))


def normalize_sales_dtypes(df: pd.DataFrame, date_col: str = DATE_COL) -> pd.DataFrame:
    """
    Normalize mixed representations inside sales columns so dedupe keys compare equal.

    Covers all ``DEDUPE_KEYS`` columns:
      dealer_code, invoice, lineitem -> integer-id strings (``1153956131.0`` -> ``1153956131``)
      sku_no -> preserve leading zeros, strip trailing ``.0`` only
      gsr, final_sales_vol -> canonical numeric strings
    """
    out = df.copy()

    for col in INTEGER_ID_COLS:
        if col in out.columns:
            out[col] = out[col].map(_normalize_integer_id_value).astype("string")

    for col in PRESERVE_ZERO_ID_COLS:
        if col in out.columns:
            out[col] = out[col].map(_normalize_preserve_zero_id_value).astype("string")

    for col in NUMERIC_VALUE_COLS:
        if col in out.columns:
            out[col] = out[col].map(_normalize_numeric_value).astype("string")

    if date_col in out.columns:
        out[date_col] = pd.to_datetime(out[date_col], errors="coerce")

    for col in out.columns:
        if col in {date_col, *INTEGER_ID_COLS, *PRESERVE_ZERO_ID_COLS, *NUMERIC_VALUE_COLS}:
            continue
        ser = out[col]
        if (
            is_object_dtype(ser)
            or ser.dtype == "string"
            or isinstance(ser.dtype, pd.CategoricalDtype)
        ):
            out[col] = ser.astype("string").str.strip()
            out[col] = out[col].replace({"": pd.NA, "nan": pd.NA, "None": pd.NA, "null": pd.NA})

    return out


def make_columns_parquet_safe(df: pd.DataFrame, date_col: str) -> pd.DataFrame:
    """Normalize sales dtypes, then keep parquet-friendly pandas types."""
    return normalize_sales_dtypes(df, date_col=date_col)


def drop_rows_missing_dealer_or_invoice_date(
    df: pd.DataFrame,
    *,
    dealer_col: str = "dealer_code",
    date_col: str = DATE_COL,
    label: str = "batch",
) -> pd.DataFrame:
    """Drop rows with empty/missing ``dealer_code`` or unparseable ``invoice_date``."""
    missing_cols = [c for c in (dealer_col, date_col) if c not in df.columns]
    if missing_cols:
        raise KeyError(f"Required columns missing for row filter: {missing_cols}")

    dealer = df[dealer_col].astype("string").str.strip()
    dealer_ok = dealer.notna() & (dealer != "") & ~dealer.str.lower().isin(
        ["nan", "none", "null"]
    )
    date_ok = pd.to_datetime(df[date_col], errors="coerce").notna()
    keep = dealer_ok & date_ok

    before = len(df)
    removed = int((~keep).sum())
    out = df.loc[keep].copy()

    print("\n" + "=" * 80)
    print(f"ROW FILTER ({label})")
    print("=" * 80)
    print(f"Drop if missing: {dealer_col}, {date_col}")
    if removed:
        print(f"Removed {removed:,} invalid rows  ({before:,} -> {len(out):,})")
    else:
        print(f"No invalid rows dropped ({before:,} rows kept).")

    return out


def _sku_suffix_zero_gsr_positive_vol_mask(df: pd.DataFrame) -> pd.Series:
    """True where sku suffix in ``SKU_ZERO_GSR_BAD_SUFFIXES``, gsr=0, final_sales_vol>0."""
    sku = df["sku_no"].astype("string").str.strip().str[-3:]
    gsr = pd.to_numeric(
        df["gsr"].astype("string").str.replace(",", "", regex=False),
        errors="coerce",
    )
    vol = pd.to_numeric(
        df["final_sales_vol"].astype("string").str.replace(",", "", regex=False),
        errors="coerce",
    )
    return sku.isin(SKU_ZERO_GSR_BAD_SUFFIXES) & (gsr.fillna(0) == 0) & (vol.fillna(0) > 0)


def _sql_is_sku_suffix_zero_gsr_positive_vol_row() -> str:
    """DuckDB expression: bad row (sku suffix 999/990, gsr=0, final_sales_vol>0)."""
    suffixes = ", ".join(f"'{s}'" for s in SKU_ZERO_GSR_BAD_SUFFIXES)
    sku = "right(trim(cast(sku_no AS VARCHAR)), 3)"
    gsr = "try_cast(regexp_replace(trim(cast(gsr AS VARCHAR)), ',', '') AS DOUBLE)"
    vol = "try_cast(regexp_replace(trim(cast(final_sales_vol AS VARCHAR)), ',', '') AS DOUBLE)"
    return f"({sku} IN ({suffixes}) AND COALESCE({gsr}, 0) = 0 AND COALESCE({vol}, 0) > 0)"


# Back-compat aliases
_sku999_zero_gsr_positive_vol_mask = _sku_suffix_zero_gsr_positive_vol_mask
_sql_is_sku999_zero_gsr_positive_vol_row = _sql_is_sku_suffix_zero_gsr_positive_vol_row


def drop_sku999_zero_gsr_positive_vol_rows(
    df: pd.DataFrame,
    *,
    label: str = "batch",
) -> pd.DataFrame:
    """Drop rows where sku_no ends with 999 or 990, gsr is 0, and final_sales_vol > 0."""
    missing = [c for c in ("sku_no", "gsr", "final_sales_vol") if c not in df.columns]
    if missing:
        raise KeyError(f"Required columns missing for sku suffix filter: {missing}")

    bad = _sku_suffix_zero_gsr_positive_vol_mask(df)
    before = len(df)
    out = df.loc[~bad].copy()
    removed = int(bad.sum())

    print("\n" + "=" * 80)
    print(f"SKU SUFFIX ZERO-GSR FILTER ({label})")
    print("=" * 80)
    suffixes = ", ".join(SKU_ZERO_GSR_BAD_SUFFIXES)
    print(f"Drop if: right(sku_no,3) IN ({suffixes}) AND gsr=0 AND final_sales_vol>0")
    if removed:
        print(f"Removed {removed:,} rows  ({before:,} -> {len(out):,})")
    else:
        print(f"No matching rows dropped ({before:,} rows kept).")

    return out


def prepare_sales_excel_batch(
    df: pd.DataFrame,
    *,
    label: str = "batch",
    dedupe_keys: Optional[Tuple[str, ...]] = DEDUPE_KEYS,
) -> pd.DataFrame:
    """
    Clean an Excel batch before merge: parse dates, drop invalid rows, dedupe on ``DEDUPE_KEYS``.
    """
    df = coerce_invoice_date(df, DATE_COL, label)
    df = drop_rows_missing_dealer_or_invoice_date(df, label=label)
    if dedupe_keys:
        df = _maybe_dedupe_sales(df, dedupe_keys)
    else:
        df = normalize_sales_dtypes(df)
    df = drop_sku999_zero_gsr_positive_vol_rows(df, label=label)
    return df


def _maybe_dedupe_sales(df: pd.DataFrame, keys: Optional[Tuple[str, ...]]) -> pd.DataFrame:
    if not keys:
        return df
    missing = [k for k in keys if k not in df.columns]
    if missing:
        print(f"\nWARNING: dedupe skipped; missing columns: {missing}")
        return df
    df = normalize_sales_dtypes(df)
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


def _sql_single_quoted_literal(value: str) -> str:
    return value.replace("'", "''")


def _sql_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _sql_norm_integer_col(col: str) -> str:
    raw = f"trim(cast({_sql_ident(col)} as varchar))"
    num = f"try_cast(regexp_replace({raw}, '\\.0+$', '') as double)"
    return f"""
    CASE
      WHEN {num} IS NOT NULL AND {num} = floor({num})
      THEN cast(cast({num} as bigint) as varchar)
      ELSE {raw}
    END
    """


def _sql_norm_preserve_zero_col(col: str) -> str:
    raw = f"trim(cast({_sql_ident(col)} as varchar))"
    return f"regexp_replace({raw}, '\\.0+$', '')"


def _sql_norm_numeric_col(col: str) -> str:
    raw = f"trim(cast({_sql_ident(col)} as varchar))"
    cleaned = f"regexp_replace({raw}, ',', '')"
    num = f"try_cast({cleaned} as double)"
    return f"CASE WHEN {num} IS NOT NULL THEN cast({num} as varchar) ELSE NULL END"


def _sql_norm_dedupe_key(col: str) -> str:
    if col in INTEGER_ID_COLS:
        return _sql_norm_integer_col(col).strip()
    if col in PRESERVE_ZERO_ID_COLS:
        return _sql_norm_preserve_zero_col(col)
    if col in NUMERIC_VALUE_COLS:
        return _sql_norm_numeric_col(col).strip()
    return f"trim(cast({_sql_ident(col)} as varchar))"


def _sql_dedupe_partition_exprs(keys: Tuple[str, ...]) -> str:
    return ", ".join(_sql_norm_dedupe_key(k) for k in keys)


def _invoice_date_bounds_for_window(
    new_df: pd.DataFrame, date_col: str, buffer_days: int
) -> Optional[Tuple[pd.Timestamp, pd.Timestamp]]:
    """Finite min/max invoice_date from new rows, normalized; optional symmetric buffer."""
    if date_col not in new_df.columns:
        return None
    s = pd.to_datetime(new_df[date_col], errors="coerce")
    if s.isna().all():
        return None
    lo = pd.Timestamp(s.min()).normalize()
    hi = pd.Timestamp(s.max()).normalize()
    if pd.isna(lo) or pd.isna(hi):
        return None
    if lo > hi:
        lo, hi = hi, lo
    if buffer_days:
        buf = pd.Timedelta(days=buffer_days)
        lo = (lo - buf).normalize()
        hi = (hi + buf).normalize()
    return (lo, hi)


def _merge_with_duckdb(
    existing_path: Path,
    new_df: pd.DataFrame,
    temp_output: Path,
    dedupe_keys: Tuple[str, ...],
    date_col: str,
    drop_start: Optional[pd.Timestamp],
    drop_end: Optional[pd.Timestamp],
    overlap_date_bounds: Optional[Tuple[pd.Timestamp, pd.Timestamp]] = None,
) -> None:
    """
    Stream-style merge: read existing parquet + registered new rows, dedupe by key
    (last wins, matching pandas concat + drop_duplicates(..., keep='last')), write Parquet.

    If ``overlap_date_bounds`` is ``(lo, hi)``, existing rows with ``date_col`` strictly
    outside ``[lo, hi]`` are copied through without dedupe; rows inside the window (and
    rows with NULL ``date_col``) are unioned with ``new_sales`` and deduped. Otherwise
    the whole existing file participates in dedupe (legacy behavior).
    """
    ep = _sql_single_quoted_literal(existing_path.resolve().as_posix())
    outp = _sql_single_quoted_literal(temp_output.resolve().as_posix())
    keys = _sql_dedupe_partition_exprs(dedupe_keys)
    dcol = _sql_ident(date_col)

    drop_sql = ""
    if drop_start is not None and drop_end is not None:
        ds = _sql_single_quoted_literal(pd.Timestamp(drop_start).isoformat())
        de = _sql_single_quoted_literal(pd.Timestamp(drop_end).isoformat())
        drop_sql = f" WHERE NOT ({dcol} BETWEEN TIMESTAMP '{ds}' AND TIMESTAMP '{de}')"

    bad_row_sql = _sql_is_sku_suffix_zero_gsr_positive_vol_row()
    base_cte = f"""
            base AS (
                SELECT * FROM read_parquet('{ep}'){drop_sql}
            ),
            base_clean AS (
                SELECT * FROM base
                WHERE NOT ({bad_row_sql})
            )"""

    if overlap_date_bounds is not None:
        w_lo, w_hi = overlap_date_bounds
        wmin = _sql_single_quoted_literal(pd.Timestamp(w_lo).isoformat())
        wmax = _sql_single_quoted_literal(pd.Timestamp(w_hi).isoformat())
        sql = f"""
        COPY (
            WITH {base_cte},
            bounds AS (
                SELECT TIMESTAMP '{wmin}' AS wmin, TIMESTAMP '{wmax}' AS wmax
            ),
            old_outside AS (
                SELECT b.*
                FROM base_clean AS b
                CROSS JOIN bounds AS bd
                WHERE b.{dcol} < bd.wmin OR b.{dcol} > bd.wmax
            ),
            deduped_overlap AS (
                SELECT * EXCLUDE(__rn, __src)
                FROM (
                    SELECT
                        *,
                        row_number() OVER (
                            PARTITION BY {keys}
                            ORDER BY __src DESC
                        ) AS __rn
                    FROM (
                        SELECT b.*, CAST(0 AS BIGINT) AS __src
                        FROM base_clean AS b
                        CROSS JOIN bounds AS bd
                        WHERE b.{dcol} IS NULL
                           OR (b.{dcol} >= bd.wmin AND b.{dcol} <= bd.wmax)
                        UNION ALL BY NAME
                        SELECT *, CAST(1 AS BIGINT) AS __src FROM new_sales
                    ) AS u
                ) AS d
                WHERE __rn = 1
            )
            SELECT * FROM old_outside
            UNION ALL BY NAME
            SELECT * FROM deduped_overlap
        ) TO '{outp}' (FORMAT PARQUET, COMPRESSION SNAPPY);
        """
    else:
        sql = f"""
        COPY (
            WITH {base_cte}
            SELECT * EXCLUDE(__rn, __src)
            FROM (
                SELECT
                    *,
                    row_number() OVER (
                        PARTITION BY {keys}
                        ORDER BY __src DESC
                    ) AS __rn
                FROM (
                    SELECT *, CAST(0 AS BIGINT) AS __src FROM base_clean
                    UNION ALL BY NAME
                    SELECT *, CAST(1 AS BIGINT) AS __src FROM new_sales
                ) AS u
            ) AS d
            WHERE __rn = 1
        ) TO '{outp}' (FORMAT PARQUET, COMPRESSION SNAPPY);
        """
    con = duckdb.connect(database=":memory:")
    try:
        con.register("new_sales", new_df)
        con.execute(sql)
    finally:
        try:
            con.unregister("new_sales")
        except Exception:
            pass
        con.close()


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
        raise FileNotFoundError("No Excel files found in the provided path list.")

    return pd.concat(frames, ignore_index=True)


def resolve_merged_excel_output_path(
    out_file_name: Optional[str] = None,
    out_path: Optional[Path] = None,
    *,
    output_dir: Path = NEW_SALES_DIR,
) -> Path:
    """Resolve merged daily Excel path from ``--out`` or ``--out-file-name``."""
    if out_path is not None:
        return out_path
    if out_file_name:
        name = out_file_name.strip()
        if not name:
            raise ValueError("out_file_name must not be empty")
        if not name.lower().endswith(".xlsx"):
            name = f"{name}.xlsx"
        return output_dir / name
    return MERGED_DAILY_SALES_XLSX


def merge_daily_sales_excels(
    input_dir: Optional[Path] = None,
    output_path: Optional[Path] = None,
    *,
    schema_parquet: Optional[Path] = None,
) -> Path:
    """
    Merge all ``.xlsx`` under ``daily/`` into one file: drop invalid rows, dedupe on ``DEDUPE_KEYS``.
    """
    input_dir = input_dir or DAILY_SALES_DIR
    output_path = output_path or MERGED_DAILY_SALES_XLSX

    if not input_dir.is_dir():
        raise FileNotFoundError(f"Daily sales directory not found: {input_dir}")

    excel_paths = sorted(input_dir.glob("**/*.xlsx"))
    if not excel_paths:
        raise FileNotFoundError(f"No Excel files under: {input_dir}")

    print("=" * 80)
    print("DAILY SALES MERGE")
    print("=" * 80)
    print(f"Input dir:  {input_dir}")
    print(f"Output:     {output_path}")
    print(f"Files ({len(excel_paths)}):")
    for p in excel_paths:
        print(f" - {p.relative_to(input_dir)}")

    df = load_excel_files(excel_paths)
    print(f"\nRaw concatenated rows: {len(df):,}")

    ref = schema_parquet or SALES_PARQUET_PATH
    if ref.exists():
        parquet_cols = parquet_column_names(ref)
        compare_columns(parquet_cols, df)
        df = df[[c for c in parquet_cols]]

    df = prepare_sales_excel_batch(df, label="daily sales batch")
    df = df.drop(columns=["__source_file"], errors="ignore")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_excel(output_path, index=False, engine="openpyxl")
    print(f"\nWrote merged daily sales: {output_path}  ({len(df):,} rows)")
    return output_path


# =============================================================================
# SCHEMA CHECK
# =============================================================================
def parquet_column_names(path: Path) -> List[str]:
    """Parquet file footer only — no column data read."""
    return list(pq.read_schema(path).names)


def parquet_row_count(path: Path) -> int:
    """Row count from Parquet metadata only."""
    return int(pq.ParquetFile(path).metadata.num_rows)


def compare_columns(parquet_cols: List[str], excel_df: pd.DataFrame) -> None:
    excel_cols = [c for c in excel_df.columns if c != "__source_file"]

    parquet_set = set(parquet_cols)
    excel_set = set(excel_cols)

    missing_in_excel = sorted(parquet_set - excel_set)
    extra_in_excel = sorted(excel_set - parquet_set)

    print("\n" + "=" * 80)
    print("SCHEMA CHECK")
    print("=" * 80)
    print(f"Parquet columns ({len(parquet_cols)}): {parquet_cols}  (from file schema, not full load)")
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
# MAIN
# =============================================================================
def main() -> None:
    print("=" * 80)
    print("Sales merge started")
    print("=" * 80)
    print(
        f"Engine: {'duckdb (streaming merge)' if USE_DUCKDB_MERGE and DEDUPE_KEYS else 'pandas (full load)'}"
    )

    excel_paths = sorted(NEW_SALES_DIR.glob("*.xlsx"))
    if len(excel_paths) == 0:
        raise FileNotFoundError(f"No Excel files found in: {NEW_SALES_DIR}")

    print(f"\nFound {len(excel_paths)} Excel file(s) for parquet merge.")
    for p in excel_paths:
        print(f" - {p.name}")

    if not SALES_PARQUET_PATH.exists():
        raise FileNotFoundError(f"Parquet file not found: {SALES_PARQUET_PATH}")

    parquet_cols = parquet_column_names(SALES_PARQUET_PATH)
    existing_rows = parquet_row_count(SALES_PARQUET_PATH)

    new_sales_df = load_excel_files(excel_paths)
    compare_columns(parquet_cols, new_sales_df)
    new_sales_df = new_sales_df[[c for c in parquet_cols]]

    new_sales_df = prepare_sales_excel_batch(new_sales_df, label="new excel files")

    print("\n" + "=" * 80)
    print("ROW COUNTS BEFORE MERGE")
    print("=" * 80)
    print(f"Existing parquet rows: {existing_rows:,}  (metadata; file not fully loaded)")
    print(f"New Excel rows:        {len(new_sales_df):,}")

    overlap_bounds: Optional[Tuple[pd.Timestamp, pd.Timestamp]] = None
    if USE_DATE_WINDOW_DEDUPE:
        overlap_bounds = _invoice_date_bounds_for_window(
            new_sales_df, DATE_COL, _DATE_WINDOW_BUF_DAYS
        )
    if overlap_bounds and DATE_COL not in parquet_cols:
        print(
            f"\nWARNING: {DATE_COL} not in parquet schema; "
            "disabling date-window dedupe (full-file dedupe)."
        )
        overlap_bounds = None

    use_duckdb = bool(USE_DUCKDB_MERGE and DEDUPE_KEYS)
    if use_duckdb and DROP_START and DROP_END:
        print("\n" + "=" * 80)
        print("DATE SLICE REMOVAL (DuckDB WHERE on existing file)")
        print("=" * 80)
        print(
            f"Excluding existing rows where {DATE_COL} is between "
            f"{DROP_START.date()} and {DROP_END.date()} (in-query filter)."
        )

    merge_tmp = OUTPUT_PATH.parent / f"{OUTPUT_PATH.stem}.merge_tmp.parquet"
    if merge_tmp.exists():
        merge_tmp.unlink()

    if use_duckdb:
        print("\n" + "=" * 80)
        print("MERGE + DEDUPE (DuckDB)")
        print("=" * 80)
        print(f"Keys: {DEDUPE_KEYS}  (new rows win on key collision; same as pandas keep='last')")
        if overlap_bounds:
            lo, hi = overlap_bounds
            buf_note = (
                f" (±{_DATE_WINDOW_BUF_DAYS} day buffer)"
                if _DATE_WINDOW_BUF_DAYS
                else ""
            )
            print(
                f"Date-window dedupe on existing file: {DATE_COL} in [{lo.date()} .. {hi.date()}]{buf_note}; "
                "rows outside window pass through unchanged."
            )
            print(
                "Assumes DEDUPE_KEYS collisions only matter inside this window; "
                "set SALES_MERGE_DATE_WINDOW_DEDUPE=0 for full-file dedupe."
            )
        else:
            print("Date-window dedupe: off (full existing file in dedupe set).")
        print(f"Writing to temp file: {merge_tmp}")
        try:
            _merge_with_duckdb(
                SALES_PARQUET_PATH,
                new_sales_df,
                merge_tmp,
                DEDUPE_KEYS,
                DATE_COL,
                DROP_START,
                DROP_END,
                overlap_date_bounds=overlap_bounds,
            )
        except Exception:
            if merge_tmp.exists():
                merge_tmp.unlink()
            raise

        final_rows = parquet_row_count(merge_tmp)
        combined = existing_rows + len(new_sales_df)
        if DROP_START and DROP_END:
            combined = None  # unknown without scanning
        if combined is not None:
            removed = combined - final_rows
            print(f"Rows removed by dedupe / key collision: {removed:,}  ({combined:,} -> {final_rows:,})")
        else:
            print(f"Final row count (from output file): {final_rows:,}")

        if SKIP_BACKUP:
            print(f"\nSkipping backup (SALES_MERGE_SKIP_BACKUP=1).")
        else:
            print(f"\nCopying backup to: {BACKUP_PATH}")
            shutil.copy2(SALES_PARQUET_PATH, BACKUP_PATH)

        print(f"Replacing merged parquet: {OUTPUT_PATH}")
        os.replace(merge_tmp, OUTPUT_PATH)

        print("\n✅ Merge complete.")
        if not SKIP_BACKUP:
            print(f"Backup saved at: {BACKUP_PATH}")
        print(f"Updated parquet saved at: {OUTPUT_PATH}")
        return

    # Legacy path: full parquet into pandas + concat + drop_duplicates
    sales_df = drop_sku999_zero_gsr_positive_vol_rows(
        normalize_sales_dtypes(load_parquet(SALES_PARQUET_PATH)),
        label="existing parquet",
    )

    if DROP_START and DROP_END:
        drop_mask = sales_df[DATE_COL].between(DROP_START, DROP_END, inclusive="both")
        dropped_rows = int(drop_mask.sum())
        filtered_sales_df = sales_df.loc[~drop_mask].copy()
        print("\n" + "=" * 80)
        print("DATE SLICE REMOVAL")
        print("=" * 80)
        print(
            f"Removing rows from parquet where {DATE_COL} is between "
            f"{DROP_START.date()} and {DROP_END.date()}"
        )
        print(f"Rows removed: {dropped_rows:,}")
        print(f"Remaining parquet rows: {len(filtered_sales_df):,}")
    else:
        filtered_sales_df = sales_df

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

    final_df = make_columns_parquet_safe(final_df, DATE_COL)

    print("\n" + "=" * 80)
    print("FINAL COUNTS")
    print("=" * 80)
    print(f"Final row count: {len(final_df):,}")

    if SKIP_BACKUP:
        print(f"\nSkipping backup (SALES_MERGE_SKIP_BACKUP=1).")
    else:
        print(f"\nCopying backup to: {BACKUP_PATH}")
        shutil.copy2(SALES_PARQUET_PATH, BACKUP_PATH)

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