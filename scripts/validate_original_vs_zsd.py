"""
Validate Power BI / original sales files against ZSD billing CSV exports.

Filters both sides to May 2026 invoice dates (default 2026-05-01 .. 2026-05-31).
ZSD is split into non-sample vs sample rows (sku suffix 999/990, gsr=0, vol>0).

Writes 4 files:
  - may2026_diff_summary.csv
  - may2026_powerbi_only_not_in_zsd.csv
  - may2026_zsd_without_samples_not_in_powerbi.csv
  - may2026_zsd_with_samples_not_in_powerbi.csv

Usage (from repo root)::

    python scripts/validate_original_vs_zsd.py
    python scripts/validate_original_vs_zsd.py --date-start 2026-05-01 --date-end 2026-05-31
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.sales_merging import (  # noqa: E402
    _read_excel_one,
    _sku_suffix_zero_gsr_positive_vol_mask,
    coerce_invoice_date,
    normalize_columns,
    normalize_sales_dtypes,
)

ORIGINAL_DIR = ROOT / "data" / "raw" / "original_files"
ZSD_DIR = ROOT / "data" / "raw" / "zsd_files"
OUT_DIR = ROOT / "data" / "raw" / "zsd_validation"

DEFAULT_DATE_START = "2026-05-01"
DEFAULT_DATE_END = "2026-05-31"

OUT_SUMMARY = OUT_DIR / "may2026_diff_summary.csv"
OUT_POWERBI_ONLY = OUT_DIR / "may2026_powerbi_only_not_in_zsd.csv"
OUT_ZSD_NO_SAMPLES_ONLY = OUT_DIR / "may2026_zsd_without_samples_not_in_powerbi.csv"
OUT_ZSD_SAMPLES_ONLY = OUT_DIR / "may2026_zsd_with_samples_not_in_powerbi.csv"

ROW_KEYS = ("dealer_code", "invoice", "lineitem", "sku_no")
METRIC_COLS = ("gsr", "final_sales_vol")
EXPORT_COLS = (
    "dealer_code",
    "invoice",
    "lineitem",
    "sku_no",
    "sku",
    "billing_type",
    "invoice_date",
    "gsr",
    "final_sales_vol",
    "__source_file",
)

ZSD_COLUMN_MAP = {
    "customer_code": "dealer_code",
    "inv_no": "invoice",
    "line_item": "lineitem",
    "sku_code": "sku_no",
    "gross_sales_revenue": "gsr",
    "inv_vol": "final_sales_vol",
    "distribution_channel": "distribution_channel_code",
    "sku_description": "sku",
}


def _parse_zsd_invoice_dates(series: pd.Series) -> pd.Series:
    """ZSD exports use DD-MM-YYYY (e.g. 01-05-2026). Do not use yearfirst parsing."""
    s = series.astype("string").str.strip()
    parsed = pd.to_datetime(s, format="%d-%m-%Y", errors="coerce")
    remaining = parsed.isna()
    if remaining.any():
        parsed.loc[remaining] = pd.to_datetime(
            s.loc[remaining], errors="coerce", dayfirst=True
        )
    return parsed.dt.normalize()


def _normalize_keys(df: pd.DataFrame) -> pd.DataFrame:
    out = normalize_sales_dtypes(df, date_col="invoice_date")
    if "invoice_date" in out.columns:
        out["invoice_date"] = pd.to_datetime(out["invoice_date"], errors="coerce").dt.normalize()
    for col in METRIC_COLS:
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce")
    if "billing_type" in out.columns:
        out["billing_type"] = out["billing_type"].astype("string").str.strip()
    return out


def _read_original_one(path: Path) -> pd.DataFrame:
    if path.suffix.lower() == ".csv":
        return pd.read_csv(path, low_memory=False)
    return _read_excel_one(path)


def load_original_frames() -> pd.DataFrame:
    paths = sorted(
        [*ORIGINAL_DIR.glob("*.xlsx"), *ORIGINAL_DIR.glob("*.csv")]
    )
    if not paths:
        raise FileNotFoundError(
            f"No Excel or CSV files in {ORIGINAL_DIR}"
        )

    frames: list[pd.DataFrame] = []
    for path in paths:
        df = _read_original_one(path)
        df = normalize_columns(df)
        df = coerce_invoice_date(df, "invoice_date", path.name)
        df["__source_file"] = path.name
        frames.append(df)
    return _normalize_keys(pd.concat(frames, ignore_index=True))


def load_zsd_frames() -> pd.DataFrame:
    paths = sorted(ZSD_DIR.glob("*.csv"))
    if not paths:
        raise FileNotFoundError(f"No CSV files in {ZSD_DIR}")

    frames: list[pd.DataFrame] = []
    for path in paths:
        df = pd.read_csv(path, low_memory=False)
        df = normalize_columns(df)
        df = df.rename(columns=ZSD_COLUMN_MAP)
        if "invoice_date" not in df.columns:
            raise KeyError(f"invoice_date column missing after normalize in {path.name}")
        df["invoice_date"] = _parse_zsd_invoice_dates(df["invoice_date"])
        df["__source_file"] = path.name
        frames.append(df)
    return _normalize_keys(pd.concat(frames, ignore_index=True))


def _filter_date_window(
    df: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp
) -> pd.DataFrame:
    if df["invoice_date"].isna().any():
        bad = int(df["invoice_date"].isna().sum())
        print(f"Warning: dropping {bad:,} rows with unparseable invoice_date")
        df = df.loc[df["invoice_date"].notna()].copy()
    mask = df["invoice_date"].between(start, end, inclusive="both")
    return df.loc[mask].copy()


def _rows_not_in(left: pd.DataFrame, right: pd.DataFrame) -> pd.DataFrame:
    key_cols = list(ROW_KEYS)
    right_keys = right[key_cols].drop_duplicates()
    merged = left.merge(right_keys, on=key_cols, how="left", indicator=True)
    return merged.loc[merged["_merge"] == "left_only"].drop(columns=["_merge"])


def _format_export(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    if "invoice_date" in out.columns:
        out["invoice_date"] = out["invoice_date"].dt.strftime("%Y-%m-%d")
    cols = [c for c in EXPORT_COLS if c in out.columns]
    return out[cols].sort_values(list(ROW_KEYS), kind="mergesort")


def _metric_totals(df: pd.DataFrame) -> dict[str, float | int]:
    return {
        "row_count": len(df),
        "total_gsr": float(df["gsr"].sum(skipna=True)),
        "total_final_sales_vol": float(df["final_sales_vol"].sum(skipna=True)),
    }


def _split_zsd_samples(zsd: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Split ZSD into regular rows vs sample promo rows (sku 999/990 suffix, gsr=0, vol>0)."""
    sample_mask = _sku_suffix_zero_gsr_positive_vol_mask(zsd)
    samples = zsd.loc[sample_mask].copy()
    no_samples = zsd.loc[~sample_mask].copy()
    print(
        f"ZSD sample split: {len(samples):,} sample rows, "
        f"{len(no_samples):,} non-sample rows "
        f"(rule: sku suffix 999/990, gsr=0, final_sales_vol>0)"
    )
    return no_samples, samples


def _summary_row(
    section: str,
    metric: str,
    *,
    powerbi: object = "",
    zsd_without_samples: object = "",
    zsd_with_samples: object = "",
    diff_powerbi_minus_zsd_no_samples: object = "",
) -> dict[str, object]:
    return {
        "section": section,
        "metric": metric,
        "powerbi": powerbi,
        "zsd_without_samples": zsd_without_samples,
        "zsd_with_samples": zsd_with_samples,
        "diff_powerbi_minus_zsd_no_samples": diff_powerbi_minus_zsd_no_samples,
    }


def _build_summary_rows(
    *,
    date_start: pd.Timestamp,
    date_end: pd.Timestamp,
    filter_stats: dict[str, int],
    sample_stats: dict[str, int],
    powerbi: pd.DataFrame,
    zsd_no_samples: pd.DataFrame,
    zsd_samples: pd.DataFrame,
    only_powerbi: pd.DataFrame,
    only_zsd_no_samples: pd.DataFrame,
    only_zsd_samples: pd.DataFrame,
    in_both: pd.DataFrame,
    metric_mismatch: pd.DataFrame,
) -> pd.DataFrame:
    pb = _metric_totals(powerbi)
    zns = _metric_totals(zsd_no_samples)
    zs = _metric_totals(zsd_samples)
    only_pb = _metric_totals(only_powerbi)
    only_zns = _metric_totals(only_zsd_no_samples)
    only_zs = _metric_totals(only_zsd_samples)

    both_pb_gsr = float(in_both["gsr_orig"].sum(skipna=True)) if len(in_both) else 0.0
    both_zns_gsr = float(in_both["gsr_zsd"].sum(skipna=True)) if len(in_both) else 0.0
    both_pb_vol = (
        float(in_both["final_sales_vol_orig"].sum(skipna=True)) if len(in_both) else 0.0
    )
    both_zns_vol = (
        float(in_both["final_sales_vol_zsd"].sum(skipna=True)) if len(in_both) else 0.0
    )

    rows: list[dict[str, object]] = [
        _summary_row(
            "date_filter",
            "window_start",
            powerbi=str(date_start.date()),
            zsd_without_samples=str(date_start.date()),
            zsd_with_samples=str(date_start.date()),
        ),
        _summary_row(
            "date_filter",
            "window_end",
            powerbi=str(date_end.date()),
            zsd_without_samples=str(date_end.date()),
            zsd_with_samples=str(date_end.date()),
        ),
        _summary_row(
            "date_filter",
            "rows_loaded",
            powerbi=filter_stats["orig_loaded"],
            zsd_without_samples=filter_stats["zsd_loaded"],
            zsd_with_samples=filter_stats["zsd_loaded"],
            diff_powerbi_minus_zsd_no_samples=filter_stats["orig_loaded"] - filter_stats["zsd_loaded"],
        ),
        _summary_row(
            "date_filter",
            "rows_in_may_window",
            powerbi=filter_stats["orig_in_window"],
            zsd_without_samples=filter_stats["zsd_in_window"],
            zsd_with_samples=filter_stats["zsd_in_window"],
            diff_powerbi_minus_zsd_no_samples=filter_stats["orig_in_window"] - filter_stats["zsd_in_window"],
        ),
        _summary_row(
            "date_filter",
            "rows_excluded_outside_window",
            powerbi=filter_stats["orig_excluded"],
            zsd_without_samples=filter_stats["zsd_excluded"],
            zsd_with_samples=filter_stats["zsd_excluded"],
            diff_powerbi_minus_zsd_no_samples=filter_stats["orig_excluded"] - filter_stats["zsd_excluded"],
        ),
        _summary_row(
            "zsd_sample_split",
            "rows_in_may_after_date_filter",
            zsd_without_samples=sample_stats["zsd_in_window"],
            zsd_with_samples=sample_stats["zsd_in_window"],
        ),
        _summary_row(
            "zsd_sample_split",
            "sample_rows",
            zsd_with_samples=sample_stats["sample_rows"],
        ),
        _summary_row(
            "zsd_sample_split",
            "non_sample_rows",
            zsd_without_samples=sample_stats["non_sample_rows"],
        ),
        _summary_row(
            "totals_in_may",
            "row_count",
            powerbi=pb["row_count"],
            zsd_without_samples=zns["row_count"],
            zsd_with_samples=zs["row_count"],
            diff_powerbi_minus_zsd_no_samples=pb["row_count"] - zns["row_count"],
        ),
        _summary_row(
            "totals_in_may",
            "total_gsr",
            powerbi=pb["total_gsr"],
            zsd_without_samples=zns["total_gsr"],
            zsd_with_samples=zs["total_gsr"],
            diff_powerbi_minus_zsd_no_samples=pb["total_gsr"] - zns["total_gsr"],
        ),
        _summary_row(
            "totals_in_may",
            "total_final_sales_vol",
            powerbi=pb["total_final_sales_vol"],
            zsd_without_samples=zns["total_final_sales_vol"],
            zsd_with_samples=zs["total_final_sales_vol"],
            diff_powerbi_minus_zsd_no_samples=pb["total_final_sales_vol"] - zns["total_final_sales_vol"],
        ),
        _summary_row(
            "powerbi_only_not_in_zsd_no_samples",
            "row_count",
            powerbi=only_pb["row_count"],
            diff_powerbi_minus_zsd_no_samples=only_pb["row_count"],
        ),
        _summary_row(
            "powerbi_only_not_in_zsd_no_samples",
            "total_gsr",
            powerbi=only_pb["total_gsr"],
            diff_powerbi_minus_zsd_no_samples=only_pb["total_gsr"],
        ),
        _summary_row(
            "powerbi_only_not_in_zsd_no_samples",
            "total_final_sales_vol",
            powerbi=only_pb["total_final_sales_vol"],
            diff_powerbi_minus_zsd_no_samples=only_pb["total_final_sales_vol"],
        ),
        _summary_row(
            "zsd_no_samples_not_in_powerbi",
            "row_count",
            zsd_without_samples=only_zns["row_count"],
            diff_powerbi_minus_zsd_no_samples=-only_zns["row_count"],
        ),
        _summary_row(
            "zsd_no_samples_not_in_powerbi",
            "total_gsr",
            zsd_without_samples=only_zns["total_gsr"],
            diff_powerbi_minus_zsd_no_samples=-only_zns["total_gsr"],
        ),
        _summary_row(
            "zsd_no_samples_not_in_powerbi",
            "total_final_sales_vol",
            zsd_without_samples=only_zns["total_final_sales_vol"],
            diff_powerbi_minus_zsd_no_samples=-only_zns["total_final_sales_vol"],
        ),
        _summary_row(
            "zsd_samples_not_in_powerbi",
            "row_count",
            zsd_with_samples=only_zs["row_count"],
        ),
        _summary_row(
            "zsd_samples_not_in_powerbi",
            "total_gsr",
            zsd_with_samples=only_zs["total_gsr"],
        ),
        _summary_row(
            "zsd_samples_not_in_powerbi",
            "total_final_sales_vol",
            zsd_with_samples=only_zs["total_final_sales_vol"],
        ),
        _summary_row(
            "powerbi_vs_zsd_no_samples_matched",
            "row_count",
            powerbi=len(in_both),
            zsd_without_samples=len(in_both),
            diff_powerbi_minus_zsd_no_samples=0,
        ),
        _summary_row(
            "powerbi_vs_zsd_no_samples_matched",
            "total_gsr",
            powerbi=both_pb_gsr,
            zsd_without_samples=both_zns_gsr,
            diff_powerbi_minus_zsd_no_samples=both_pb_gsr - both_zns_gsr,
        ),
        _summary_row(
            "powerbi_vs_zsd_no_samples_matched",
            "total_final_sales_vol",
            powerbi=both_pb_vol,
            zsd_without_samples=both_zns_vol,
            diff_powerbi_minus_zsd_no_samples=both_pb_vol - both_zns_vol,
        ),
        _summary_row(
            "powerbi_vs_zsd_no_samples_matched",
            "metric_mismatch_count",
            powerbi=len(metric_mismatch),
            zsd_without_samples=len(metric_mismatch),
            diff_powerbi_minus_zsd_no_samples=0,
        ),
    ]
    return pd.DataFrame(rows)


def _row_level_compare(orig: pd.DataFrame, zsd: pd.DataFrame) -> dict[str, pd.DataFrame]:
    key_cols = list(ROW_KEYS)
    o = orig[key_cols + list(METRIC_COLS) + ["billing_type", "invoice_date", "__source_file"]].copy()
    z = zsd[key_cols + list(METRIC_COLS) + ["billing_type", "invoice_date", "__source_file"]].copy()

    merged = o.merge(
        z,
        on=key_cols,
        how="outer",
        suffixes=("_orig", "_zsd"),
        indicator=True,
    )
    merged["gsr_diff"] = merged["gsr_orig"].fillna(0) - merged["gsr_zsd"].fillna(0)
    merged["vol_diff"] = (
        merged["final_sales_vol_orig"].fillna(0) - merged["final_sales_vol_zsd"].fillna(0)
    )

    only_orig = merged.loc[merged["_merge"] == "left_only"].copy()
    only_zsd = merged.loc[merged["_merge"] == "right_only"].copy()
    both = merged.loc[merged["_merge"] == "both"].copy()
    metric_mismatch = both.loc[
        (both["gsr_diff"].abs() > 0.01) | (both["vol_diff"].abs() > 0.01)
    ].copy()

    return {
        "only_in_original": only_orig,
        "only_in_zsd": only_zsd,
        "in_both": both,
        "metric_mismatch": metric_mismatch.sort_values(
            by="gsr_diff", key=lambda s: s.abs(), ascending=False
        ),
    }


def run_validation(
    date_start: Optional[str] = None,
    date_end: Optional[str] = None,
) -> tuple[Path, Path, Path, Path]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    date_start_ts = pd.Timestamp(date_start or DEFAULT_DATE_START).normalize()
    date_end_ts = pd.Timestamp(date_end or DEFAULT_DATE_END).normalize()

    orig_all = load_original_frames()
    zsd_all = load_zsd_frames()

    powerbi = _filter_date_window(orig_all, date_start_ts, date_end_ts)
    zsd_may = _filter_date_window(zsd_all, date_start_ts, date_end_ts)
    zsd_no_samples, zsd_samples = _split_zsd_samples(zsd_may)

    filter_stats = {
        "orig_loaded": len(orig_all),
        "orig_in_window": len(powerbi),
        "orig_excluded": len(orig_all) - len(powerbi),
        "zsd_loaded": len(zsd_all),
        "zsd_in_window": len(zsd_may),
        "zsd_excluded": len(zsd_all) - len(zsd_may),
    }
    sample_stats = {
        "zsd_in_window": len(zsd_may),
        "sample_rows": len(zsd_samples),
        "non_sample_rows": len(zsd_no_samples),
    }
    print(
        f"Date filter {date_start_ts.date()} to {date_end_ts.date()}: "
        f"Power BI {filter_stats['orig_in_window']:,}/{filter_stats['orig_loaded']:,}, "
        f"ZSD {filter_stats['zsd_in_window']:,}/{filter_stats['zsd_loaded']:,} "
        f"({filter_stats['zsd_excluded']:,} ZSD rows excluded outside window)"
    )

    only_powerbi = _rows_not_in(powerbi, zsd_no_samples)
    only_zsd_no_samples = _rows_not_in(zsd_no_samples, powerbi)
    only_zsd_samples = _rows_not_in(zsd_samples, powerbi)
    row_frames = _row_level_compare(powerbi, zsd_no_samples)

    powerbi_only_export = _format_export(only_powerbi)
    zsd_no_samples_export = _format_export(only_zsd_no_samples)
    zsd_samples_export = _format_export(only_zsd_samples)
    summary_df = _build_summary_rows(
        date_start=date_start_ts,
        date_end=date_end_ts,
        filter_stats=filter_stats,
        sample_stats=sample_stats,
        powerbi=powerbi,
        zsd_no_samples=zsd_no_samples,
        zsd_samples=zsd_samples,
        only_powerbi=only_powerbi,
        only_zsd_no_samples=only_zsd_no_samples,
        only_zsd_samples=only_zsd_samples,
        in_both=row_frames["in_both"],
        metric_mismatch=row_frames["metric_mismatch"],
    )

    powerbi_only_export.to_csv(OUT_POWERBI_ONLY, index=False)
    zsd_no_samples_export.to_csv(OUT_ZSD_NO_SAMPLES_ONLY, index=False)
    zsd_samples_export.to_csv(OUT_ZSD_SAMPLES_ONLY, index=False)
    summary_df.to_csv(OUT_SUMMARY, index=False)

    print("")
    print("Output files:")
    print(f"  1) Summary:                         {OUT_SUMMARY}")
    print(f"  2) Power BI only (not in ZSD):       {OUT_POWERBI_ONLY} ({len(powerbi_only_export):,} rows)")
    print(
        f"  3) ZSD w/o samples (not in Power BI): {OUT_ZSD_NO_SAMPLES_ONLY} "
        f"({len(zsd_no_samples_export):,} rows)"
    )
    print(
        f"  4) ZSD samples (not in Power BI):    {OUT_ZSD_SAMPLES_ONLY} "
        f"({len(zsd_samples_export):,} rows)"
    )
    print("")
    print(summary_df.to_string(index=False))

    return OUT_SUMMARY, OUT_POWERBI_ONLY, OUT_ZSD_NO_SAMPLES_ONLY, OUT_ZSD_SAMPLES_ONLY


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate original sales files vs ZSD exports.")
    parser.add_argument(
        "--date-start",
        default=DEFAULT_DATE_START,
        help=f"Inclusive start date (YYYY-MM-DD). Default: {DEFAULT_DATE_START}",
    )
    parser.add_argument(
        "--date-end",
        default=DEFAULT_DATE_END,
        help=f"Inclusive end date (YYYY-MM-DD). Default: {DEFAULT_DATE_END}",
    )
    args = parser.parse_args()
    run_validation(date_start=args.date_start, date_end=args.date_end)


if __name__ == "__main__":
    main()
