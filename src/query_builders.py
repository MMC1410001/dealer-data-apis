"""
Pure query-building and formatting functions shared by data_service.py.

All build_* functions accept a DuckDB connection/cursor as first argument.
They do NOT open or manage connections themselves.

Table name constants match the in-memory tables created by data_service.py.
"""
from __future__ import annotations

import html
import math
import os
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

from src.config import CHANNEL_MAP
from src.utils_time import windows_for_filter

# ---------------------------------------------------------------------------
# In-memory table names (created by data_service on startup)
# ---------------------------------------------------------------------------
TABLE_BASE = "t_base"
TABLE_CAT = "t_cat"
TABLE_CH = "t_ch"
TABLE_SB = "t_sb"

# ---------------------------------------------------------------------------
# Filter / dimension constants
# ---------------------------------------------------------------------------
FILTERS: List[str] = ["MTD", "YTD", "QTD", "PREVIOUS MONTH", "PREVIOUS QUARTER"]

ALLOWED_CATEGORY_NAMES: List[str] = [
    "Collaterals",
    "Colorants",
    "Company PS",
    "Enamels",
    "Exterior",
    "Inst. Ext. Waterproofing Spl",
    "Institutional Exterior Paints Regular",
    "Institutional Exterior Waterproofing Reg",
    "Institutional Interior Paints Regular",
    "Institutional Metal Regular",
    "Interior",
    "Painting Tools",
    "Unknown",
    "Waterproofing",
    "Wood Paints",
]
SUBBRAND_CANONICAL: List[str] = [
    "Alldry", "Allwood", "Allwood Pro", "Artist", "Calista",
    "Collaterals", "One", "Prime", "Sample Kit", "Style",
]
ALLOWED_SUBBRAND_NAMES: List[str] = SUBBRAND_CANONICAL + ["Others"]
ALLOWED_CHANNEL_IDS: List[str] = ["10", "11", "12", "21"]


def _canonicalize_subbrand_filters(tokens: List[str]) -> List[str]:
    by_lc = {n.lower(): n for n in ALLOWED_SUBBRAND_NAMES}
    return [by_lc[t.lower()] for t in tokens]


def _canonicalize_category_filters(tokens: List[str]) -> List[str]:
    by_lc = {n.lower(): n for n in ALLOWED_CATEGORY_NAMES}
    return [by_lc[t.lower()] for t in tokens]


# ---------------------------------------------------------------------------
# Scalar utilities
# ---------------------------------------------------------------------------

def _metric_sum_cols() -> Tuple[str, str]:
    return "value_sum", "volume_sum"


def _r2(x: Any) -> float:
    try:
        return round(float(x or 0.0), 2)
    except Exception:
        return 0.0


def _growth_pct(cur: float, prev: float) -> float:
    cur = float(cur or 0.0)
    prev = float(prev or 0.0)
    if prev == 0:
        return 0.0 if cur == 0 else 100.0
    return _r2(((cur - prev) / abs(prev)) * 100.0)


def _growth_pct_sql(cur_expr: str, prev_expr: str) -> str:
    return f"""
    CASE
      WHEN COALESCE({prev_expr}, 0) = 0 THEN
        CASE WHEN COALESCE({cur_expr}, 0) = 0 THEN 0 ELSE 100 END
      ELSE ((COALESCE({cur_expr}, 0) - {prev_expr}) / ABS({prev_expr})) * 100
    END
    """.strip()


def _quarter_label_from_date_sql(date_col: str = "invoice_date") -> str:
    return f"""
      CASE
        WHEN EXTRACT(month FROM {date_col}) IN (4,5,6) THEN 'Q1'
        WHEN EXTRACT(month FROM {date_col}) IN (7,8,9) THEN 'Q2'
        WHEN EXTRACT(month FROM {date_col}) IN (10,11,12) THEN 'Q3'
        ELSE 'Q4'
      END
    """


def _nice_top(max_val: float) -> float:
    max_val = float(max_val or 0.0)
    if max_val <= 0:
        return 0.0
    if max_val < 1_000:
        step = 100
    elif max_val < 1_00_000:
        step = 1_000
    elif max_val < 1_00_00_000:
        step = 1_00_000
    else:
        step = 1_00_00_000
    return math.ceil(max_val / step) * step


def _axis_ticks_equal(max_val: float) -> List[float]:
    top = _nice_top(max_val)
    if top <= 0:
        return [0.0, 0.0, 0.0, 0.0, 0.0]
    step = top / 4.0
    return [0.0, step, 2 * step, 3 * step, top]


def _fmt_value_indian(n: float) -> str:
    n = float(n or 0.0)
    if n == 0:
        return "0"
    absn = abs(n)
    if absn <= 99_999:
        return str(int(round(n)))
    if absn >= 1_00_00_000:
        v = n / 1_00_00_000
        s = f"{v:.1f}Cr"
        return s.replace(".0Cr", "Cr")
    v = n / 1_00_000
    s = f"{v:.1f}L"
    return s.replace(".0L", "L")


def _fmt_volume_ltrs_or_kltrs(n: float) -> str:
    n = float(n or 0.0)
    if n == 0:
        return "0"
    absn = abs(n)
    if absn <= 999:
        return f"{int(round(n))} Ltrs"
    v = n / 1000.0
    s = f"{v:.1f} KLtrs"
    return s.replace(".0 KLtrs", " KLtrs")


def _axis_ranges_equal_fmt(max_val: float, kind: str) -> List[str]:
    ticks = _axis_ticks_equal(max_val)
    if kind == "value":
        return [_fmt_value_indian(t) for t in ticks]
    return [_fmt_volume_ltrs_or_kltrs(t) for t in ticks]


def _safe_channel_name(channel_id: Any) -> str:
    if channel_id is None:
        return "Unknown"
    try:
        cid = int(str(channel_id).strip())
    except Exception:
        return "Others"
    return CHANNEL_MAP.get(cid, "Others")


def _parse_csv(raw: Optional[str]) -> List[str]:
    if raw is None:
        return []
    parts = [x.strip() for x in str(raw).split(",") if x.strip()]
    if any(p.lower() == "all" for p in parts):
        return []
    seen: set = set()
    out = []
    for x in parts:
        k = x.lower()
        if k not in seen:
            out.append(x)
            seen.add(k)
    return out


def _sql_in_list(values: List[str]) -> str:
    return ",".join("'" + str(v).replace("'", "''") + "'" for v in values)


def _sanitize_for_message(raw: Any) -> str:
    return html.escape(str(raw), quote=True)


def _ordinal(n: int) -> str:
    if 10 <= (n % 100) <= 20:
        suf = "th"
    else:
        suf = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf}"


def _mtd_bucket_labels(end_day: int) -> Dict[str, str]:
    end_day = int(end_day or 0)

    def _cap(a: int, b: int) -> int:
        return min(end_day, b)

    b1 = f"1st-{_ordinal(_cap(1, 7))}" if end_day <= 7 else "1st-7th"
    b2 = f"8th-{_ordinal(_cap(8, 14))}" if 8 <= end_day <= 14 else "8th-14th"
    b3 = f"15th-{_ordinal(_cap(15, 21))}" if 15 <= end_day <= 21 else "15th-21st"
    b4 = f"22nd-{_ordinal(_cap(22, 28))}" if 22 <= end_day <= 28 else "22nd-28th"
    b5 = f"29th-{_ordinal(end_day)}" if end_day >= 29 else "29th-31st"
    return {
        "1st-7th": b1,
        "8th-14th": b2,
        "15th-21st": b3,
        "22nd-28th": b4,
        "29th-31st": b5,
    }


def _norm_subbrand_name(x: Any) -> str:
    s = "" if x is None else str(x)
    s = s.strip()
    return "Others" if (s == "" or s.lower() == "none" or s.lower() == "null") else s


def _overall_summary_valid_buckets(filter_key: str, w: Any) -> List[str]:
    if filter_key == "MTD":
        end_day = w.cur_end.day
        labels = _mtd_bucket_labels(end_day)
        buckets = []
        if end_day >= 1:
            buckets.append(labels["1st-7th"])
        if end_day >= 8:
            buckets.append(labels["8th-14th"])
        if end_day >= 15:
            buckets.append(labels["15th-21st"])
        if end_day >= 22:
            buckets.append(labels["22nd-28th"])
        if end_day >= 29:
            buckets.append(labels["29th-31st"])
        return buckets
    if filter_key == "PREVIOUS MONTH":
        return ["1st-7th", "8th-14th", "15th-21st", "22nd-28th", "29th-31st"]
    if filter_key == "YTD":
        return ["Q1", "Q2", "Q3", "Q4"]
    if filter_key in ("QTD", "PREVIOUS QUARTER"):
        out = []
        cur = w.cur_start
        while cur <= w.cur_end:
            lbl = cur.strftime("%b")
            if lbl not in out:
                out.append(lbl)
            cur = (cur.replace(day=1) + timedelta(days=32)).replace(day=1)
        return out
    return []


def _overall_summary_x_bucket_sql(
    filter_key: str,
    date_col: str = "invoice_date",
    *,
    mtd_end_day: Optional[int] = None,
) -> str:
    if filter_key == "MTD":
        end_day = int(mtd_end_day or 0)
        labels = _mtd_bucket_labels(end_day) if end_day > 0 else {
            "1st-7th": "1st-7th",
            "8th-14th": "8th-14th",
            "15th-21st": "15th-21st",
            "22nd-28th": "22nd-28th",
            "29th-31st": "29th-31st",
        }
        return f"""
        CASE
          WHEN EXTRACT(day FROM {date_col}) BETWEEN 1 AND 7 THEN '{labels["1st-7th"]}'
          WHEN EXTRACT(day FROM {date_col}) BETWEEN 8 AND 14 THEN '{labels["8th-14th"]}'
          WHEN EXTRACT(day FROM {date_col}) BETWEEN 15 AND 21 THEN '{labels["15th-21st"]}'
          WHEN EXTRACT(day FROM {date_col}) BETWEEN 22 AND 28 THEN '{labels["22nd-28th"]}'
          ELSE '{labels["29th-31st"]}'
        END
        """
    if filter_key == "PREVIOUS MONTH":
        return f"""
        CASE
          WHEN EXTRACT(day FROM {date_col}) BETWEEN 1 AND 7 THEN '1st-7th'
          WHEN EXTRACT(day FROM {date_col}) BETWEEN 8 AND 14 THEN '8th-14th'
          WHEN EXTRACT(day FROM {date_col}) BETWEEN 15 AND 21 THEN '15th-21st'
          WHEN EXTRACT(day FROM {date_col}) BETWEEN 22 AND 28 THEN '22nd-28th'
          ELSE '29th-31st'
        END
        """
    if filter_key == "YTD":
        return _quarter_label_from_date_sql(date_col)
    if filter_key in ("QTD", "PREVIOUS QUARTER"):
        return f"strftime({date_col}, '%b')"
    raise ValueError(f"Unsupported filter {filter_key}")


# ---------------------------------------------------------------------------
# Build functions — each takes a DuckDB connection/cursor as first argument
# ---------------------------------------------------------------------------

def build_overall_summary(
    con: Any,
    dealer_id: str,
    as_of_d: date,
    ch_list: List[str],
    distributionChannel: str,
) -> Dict[str, Any]:
    value_col, volume_col = _metric_sum_cols()
    data_rows: List[Dict[str, Any]] = []
    xaxis_ranges: Dict[str, List[str]] = {}

    wins = {fk: windows_for_filter(fk, as_of_d) for fk in FILTERS}
    gmin = min(w.cur_start for w in wins.values())
    gmax = max(w.cur_end for w in wins.values())

    ch_filter_sql = f"AND CAST(channel_id AS VARCHAR) IN ({_sql_in_list(ch_list)})" if ch_list else ""
    q_daily = f"""
    SELECT
      CAST(invoice_date AS DATE) AS invoice_date,
      SUM(COALESCE({value_col},0))  AS value,
      SUM(COALESCE({volume_col},0)) AS volume
    FROM {TABLE_CH}
    WHERE dealer_id = ?
      AND invoice_date BETWEEN ? AND ?
      {ch_filter_sql}
    GROUP BY 1;
    """
    daily_rows = con.execute(q_daily, [dealer_id, gmin, gmax]).fetchall()
    daily_map = {d: {"value": float(v or 0), "volume": float(vol or 0)} for d, v, vol in daily_rows}

    def _bucket_for(fk: str, d: date, *, mtd_end_day: int) -> str:
        if fk in ("MTD", "PREVIOUS MONTH"):
            day = d.day
            if fk == "MTD":
                labels = _mtd_bucket_labels(mtd_end_day)
                if 1 <= day <= 7:
                    return labels["1st-7th"]
                if 8 <= day <= 14:
                    return labels["8th-14th"]
                if 15 <= day <= 21:
                    return labels["15th-21st"]
                if 22 <= day <= 28:
                    return labels["22nd-28th"]
                return labels["29th-31st"]
            if 1 <= day <= 7:
                return "1st-7th"
            if 8 <= day <= 14:
                return "8th-14th"
            if 15 <= day <= 21:
                return "15th-21st"
            if 22 <= day <= 28:
                return "22nd-28th"
            return "29th-31st"
        if fk == "YTD":
            m = d.month
            if m in (4, 5, 6):
                return "Q1"
            if m in (7, 8, 9):
                return "Q2"
            if m in (10, 11, 12):
                return "Q3"
            return "Q4"
        return d.strftime("%b")

    for fk in FILTERS:
        w = wins[fk]
        valid_buckets = _overall_summary_valid_buckets(fk, w)
        xaxis_ranges[fk] = valid_buckets
        bucket_totals: Dict[str, Dict[str, float]] = {b: {"value": 0.0, "volume": 0.0} for b in valid_buckets}
        cur = w.cur_start
        while cur <= w.cur_end:
            day_vals = daily_map.get(cur)
            if day_vals:
                b = _bucket_for(fk, cur, mtd_end_day=w.cur_end.day)
                if b in bucket_totals:
                    bucket_totals[b]["value"] += float(day_vals["value"] or 0.0)
                    bucket_totals[b]["volume"] += float(day_vals["volume"] or 0.0)
            cur += timedelta(days=1)
        for b in valid_buckets:
            vals = bucket_totals.get(b, {"value": 0.0, "volume": 0.0})
            data_rows.append({"xAxis": b, "value": vals["value"], "volume": vals["volume"], "filter": fk})

    axis_by_filter: Dict[str, Dict[str, List[str]]] = {}
    for fk in FILTERS:
        fk_rows = [r for r in data_rows if r["filter"] == fk]
        max_value = max((r["value"] for r in fk_rows), default=0.0)
        max_volume = max((r["volume"] for r in fk_rows), default=0.0)
        axis_by_filter[fk] = {
            "valueRange": _axis_ranges_equal_fmt(max_value, "value"),
            "volumeRange": _axis_ranges_equal_fmt(max_volume, "volume"),
        }

    for r in data_rows:
        r["value"] = _r2(r["value"])
        r["volume"] = _r2(r["volume"])

    return {
        "chartConfig": {
            "title": "Overall Sales Summary",
            "filters": {"timePeriod": FILTERS, "distributionChannel": ["All"] + ch_list if ch_list else ["All"]},
            "xAxis": {
                "label": "Period",
                "MTD": xaxis_ranges["MTD"],
                "YTD": xaxis_ranges["YTD"],
                "QTD": xaxis_ranges["QTD"],
                "PREVIOUS MONTH": xaxis_ranges["PREVIOUS MONTH"],
                "PREVIOUS QUARTER": xaxis_ranges["PREVIOUS QUARTER"],
            },
            "yAxis": {"label": "Value", "byFilter": axis_by_filter},
            "fy": "Apr-Mar",
        },
        "data": data_rows,
        "meta": {"dealerId": dealer_id, "asOfDate": str(as_of_d), "distributionChannel": distributionChannel},
    }


def build_top_products(
    con: Any,
    dealer_id: str,
    as_of_d: date,
    ch_list: List[str],
    distributionChannel: str,
    limit: int,
) -> Dict[str, Any]:
    value_col, volume_col = _metric_sum_cols()
    ch_filter_sql = f"AND CAST(channel_id AS VARCHAR) IN ({_sql_in_list(ch_list)})" if ch_list else ""

    wins = [windows_for_filter(fk, as_of_d) for fk in FILTERS]
    gmin = min(min(w.cur_start, w.prev_start) for w in wins)
    gmax = max(max(w.cur_end, w.prev_end) for w in wins)

    def _dsql(d: date) -> str:
        return d.isoformat()

    sum_parts: List[str] = []
    for i, w in enumerate(wins):
        sum_parts.append(
            f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
            f"THEN COALESCE({value_col},0) ELSE 0 END) AS c{i}v"
        )
        sum_parts.append(
            f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.prev_start)}' AND DATE '{_dsql(w.prev_end)}' "
            f"THEN COALESCE({value_col},0) ELSE 0 END) AS p{i}v"
        )
        sum_parts.append(
            f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
            f"THEN COALESCE({volume_col},0) ELSE 0 END) AS c{i}vol"
        )
        sum_parts.append(
            f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.prev_start)}' AND DATE '{_dsql(w.prev_end)}' "
            f"THEN COALESCE({volume_col},0) ELSE 0 END) AS p{i}vol"
        )

    n_f = len(FILTERS)
    having_any = " OR ".join(
        f"(c{i}v <> 0 OR p{i}v <> 0 OR c{i}vol <> 0 OR p{i}vol <> 0)" for i in range(n_f)
    )

    q_all = f"""
    SELECT
      COALESCE(CAST(baseproduct_id AS VARCHAR), 'UNKNOWN') AS productCode,
      MAX(COALESCE(baseproduct_name, 'Unknown')) AS productName,
      {", ".join(sum_parts)}
    FROM {TABLE_BASE}
    WHERE dealer_id = ?
      AND invoice_date BETWEEN DATE '{_dsql(gmin)}' AND DATE '{_dsql(gmax)}'
      {ch_filter_sql}
    GROUP BY 1
    HAVING {having_any}
    """
    all_rows = con.execute(q_all, [dealer_id]).fetchall()

    data: Dict[str, List[Dict[str, Any]]] = {}
    categories_by_filter: Dict[str, List[str]] = {}

    for fi, fk in enumerate(FILTERS):
        base = 2 + 4 * fi
        ranked = []
        for row in all_rows:
            code = str(row[0])
            name = str(row[1])
            cv = float(row[base] or 0)
            pv = float(row[base + 1] or 0)
            cvol = float(row[base + 2] or 0)
            pvol = float(row[base + 3] or 0)
            ranked.append((code, name, cv, pv, cvol, pvol))
        ranked.sort(key=lambda t: t[2], reverse=True)
        top_slice = ranked[:limit]
        top_ids = [t[0] for t in top_slice]
        id_to_name = {t[0]: t[1] for t in top_slice}
        out_rows: List[Dict[str, Any]] = []
        for code, name, cur_v, prev_v, cur_vol, prev_vol in top_slice:
            out_rows.append({
                "productCode": code,
                "productName": name,
                "volumethisMonth": _r2(cur_vol),
                "valuethisMonth": _r2(cur_v),
                "volumelastMonth": _r2(prev_vol),
                "valuelastMonth": _r2(prev_v),
                "growthPerc": _growth_pct(cur_v, prev_v),
            })
        data[fk] = out_rows
        categories_by_filter[fk] = [id_to_name.get(pid, "Unknown") for pid in top_ids]

    axis_by_filter: Dict[str, Dict[str, List[str]]] = {}
    for fk in FILTERS:
        fk_rows = data.get(fk, [])
        fk_max_value = 0.0
        fk_max_volume = 0.0
        for r in fk_rows:
            fk_max_value = max(fk_max_value, float(r.get("valuethisMonth", 0.0) or 0.0), float(r.get("valuelastMonth", 0.0) or 0.0))
            fk_max_volume = max(fk_max_volume, float(r.get("volumethisMonth", 0.0) or 0.0), float(r.get("volumelastMonth", 0.0) or 0.0))
        axis_by_filter[fk] = {
            "valueRange": _axis_ranges_equal_fmt(fk_max_value, "value"),
            "volumeRange": _axis_ranges_equal_fmt(fk_max_volume, "volume"),
        }

    return {
        "chartConfig": {
            "title": "Product Performance",
            "options": ["Value", "Volume"],
            "filters": FILTERS,
            "xAxis": {"label": "Products", "categoriesByFilter": categories_by_filter},
            "yAxis": {"label": "Value/Volume", "byFilter": axis_by_filter},
            "fy": "Apr-Mar",
        },
        "data": data,
        "meta": {"dealerId": dealer_id, "asOfDate": str(as_of_d), "limit": limit, "distributionChannel": distributionChannel},
    }


def build_category_breakdown(
    con: Any,
    dealer_id: str,
    as_of_d: date,
    ch_list: List[str],
    distributionChannel: str,
) -> Dict[str, Any]:
    value_col, volume_col = _metric_sum_cols()
    ch_filter_sql = f"AND CAST(channel_id AS VARCHAR) IN ({_sql_in_list(ch_list)})" if ch_list else ""

    wins = [windows_for_filter(fk, as_of_d) for fk in FILTERS]
    gmin = min(w.cur_start for w in wins)
    gmax = max(w.cur_end for w in wins)

    def _dsql(d: date) -> str:
        return d.isoformat()

    sum_parts: List[str] = []
    for i, w in enumerate(wins):
        sum_parts.append(
            f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
            f"THEN COALESCE({value_col},0) ELSE 0 END) AS c{i}v"
        )
        sum_parts.append(
            f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
            f"THEN COALESCE({volume_col},0) ELSE 0 END) AS c{i}vol"
        )

    n_f = len(FILTERS)
    having_any = " OR ".join(f"(c{i}v <> 0 OR c{i}vol <> 0)" for i in range(n_f))

    q_all = f"""
    SELECT
      COALESCE(category_name, 'Unknown')    AS category,
      COALESCE(subcategory_name, 'Unknown') AS sub_category,
      {", ".join(sum_parts)}
    FROM {TABLE_CAT}
    WHERE dealer_id = ?
      AND invoice_date BETWEEN DATE '{_dsql(gmin)}' AND DATE '{_dsql(gmax)}'
      {ch_filter_sql}
    GROUP BY 1,2
    HAVING {having_any};
    """
    rows = con.execute(q_all, [dealer_id]).fetchall()

    cat_val: Dict[str, Dict[str, float]] = {fk: {} for fk in FILTERS}
    cat_vol: Dict[str, Dict[str, float]] = {fk: {} for fk in FILTERS}
    sub_val: Dict[str, Dict[str, Dict[str, float]]] = {fk: {} for fk in FILTERS}
    sub_vol: Dict[str, Dict[str, Dict[str, float]]] = {fk: {} for fk in FILTERS}

    for r in rows:
        cat = str(r[0])
        sub = str(r[1])
        for fi, fk in enumerate(FILTERS):
            base = 2 + 2 * fi
            v = float(r[base] or 0)
            vol = float(r[base + 1] or 0)
            if v:
                cat_val[fk][cat] = cat_val[fk].get(cat, 0.0) + v
                sub_val[fk].setdefault(cat, {})
                sub_val[fk][cat][sub] = sub_val[fk][cat].get(sub, 0.0) + v
            if vol:
                cat_vol[fk][cat] = cat_vol[fk].get(cat, 0.0) + vol
                sub_vol[fk].setdefault(cat, {})
                sub_vol[fk][cat][sub] = sub_vol[fk][cat].get(sub, 0.0) + vol

    data: List[Dict[str, Any]] = []
    for fk in FILTERS:
        cats_sorted = sorted(cat_val[fk].items(), key=lambda kv: kv[1], reverse=True)
        total_value = float(sum(v for _, v in cats_sorted))
        total_volume = float(sum(cat_vol[fk].values()))

        sub_map_value: Dict[str, List[Dict[str, Any]]] = {}
        for cat, cat_total_v in cat_val[fk].items():
            items = list((sub_val[fk].get(cat) or {}).items())
            items.sort(key=lambda kv: kv[1], reverse=True)
            sub_map_value[cat] = [
                {
                    "subCategory": sc,
                    "value": _r2(v),
                    "percentageWithinCategory": _r2((v / cat_total_v * 100) if cat_total_v else 0),
                }
                for sc, v in items if float(v or 0) != 0.0
            ]

        sub_map_volume: Dict[str, List[Dict[str, Any]]] = {}
        for cat, cat_total_vol in cat_vol[fk].items():
            items = list((sub_vol[fk].get(cat) or {}).items())
            items.sort(key=lambda kv: kv[1], reverse=True)
            sub_map_volume[cat] = [
                {
                    "subCategory": sc,
                    "volume": _r2(vol),
                    "percentageWithinCategory": _r2((vol / cat_total_vol * 100) if cat_total_vol else 0),
                }
                for sc, vol in items if float(vol or 0) != 0.0
            ]

        data.append({
            "filter": fk,
            "option": "Value",
            "total": _r2(total_value),
            "points": [
                {
                    "category": cat,
                    "value": _r2(v),
                    "percentage": _r2(((v or 0) / total_value * 100) if total_value else 0),
                    "uom": "₹",
                    "subCategorySplit": sub_map_value.get(cat, []),
                }
                for cat, v in cats_sorted
            ],
        })
        cats_sorted_vol = sorted(cat_vol[fk].items(), key=lambda kv: kv[1], reverse=True)
        data.append({
            "filter": fk,
            "option": "Volume",
            "total": _r2(total_volume),
            "points": [
                {
                    "category": cat,
                    "volume": _r2(vol),
                    "percentage": _r2(((vol or 0) / total_volume * 100) if total_volume else 0),
                    "uom": "Ltrs",
                    "subCategorySplit": sub_map_volume.get(cat, []),
                }
                for cat, vol in cats_sorted_vol
            ],
        })

    return {
        "chartConfig": {
            "title": "Category wise Breakdown",
            "options": ["Value", "Volume"],
            "filters": FILTERS,
            "fy": "Apr-Mar",
        },
        "data": data,
        "meta": {"dealerId": dealer_id, "asOfDate": str(as_of_d), "distributionChannel": distributionChannel},
    }


def build_channel_split(
    con: Any,
    dealer_id: str,
    as_of_d: date,
    ch_list: List[str],
    distributionChannel: str,
) -> Dict[str, Any]:
    value_col, volume_col = _metric_sum_cols()
    ch_filter_sql = f"AND CAST(channel_id AS VARCHAR) IN ({_sql_in_list(ch_list)})" if ch_list else ""

    wins = [windows_for_filter(fk, as_of_d) for fk in FILTERS]
    gmin = min(w.cur_start for w in wins)
    gmax = max(w.cur_end for w in wins)

    def _dsql(d: date) -> str:
        return d.isoformat()

    sum_parts: List[str] = []
    for i, w in enumerate(wins):
        sum_parts.append(
            f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
            f"THEN COALESCE({value_col},0) ELSE 0 END) AS c{i}v"
        )
        sum_parts.append(
            f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
            f"THEN COALESCE({volume_col},0) ELSE 0 END) AS c{i}vol"
        )

    n_f = len(FILTERS)
    having_any = " OR ".join(f"(c{i}v <> 0 OR c{i}vol <> 0)" for i in range(n_f))

    q_all = f"""
    SELECT
      channel_id,
      {", ".join(sum_parts)}
    FROM {TABLE_CH}
    WHERE dealer_id = ?
      AND invoice_date BETWEEN DATE '{_dsql(gmin)}' AND DATE '{_dsql(gmax)}'
      {ch_filter_sql}
    GROUP BY 1
    HAVING {having_any};
    """
    rows = con.execute(q_all, [dealer_id]).fetchall()

    data: List[Dict[str, Any]] = []
    channel_set: Dict[str, float] = {}

    for fi, fk in enumerate(FILTERS):
        base = 1 + 2 * fi
        points_value: List[Dict[str, Any]] = []
        points_volume: List[Dict[str, Any]] = []
        total_value = 0.0
        total_volume = 0.0
        for r in rows:
            ch_id = r[0]
            ch_name = _safe_channel_name(ch_id)
            v = float(r[base] or 0)
            vol = float(r[base + 1] or 0)
            total_value += v
            total_volume += vol
            channel_set[ch_name] = channel_set.get(ch_name, 0.0) + v
            if v != 0:
                points_value.append({"channel": ch_name, "value": _r2(v)})
            if vol != 0:
                points_volume.append({"channel": ch_name, "volume": _r2(vol)})
        points_value.sort(key=lambda p: float(p.get("value", 0.0)), reverse=True)
        points_volume.sort(key=lambda p: float(p.get("volume", 0.0)), reverse=True)
        data.append({"filter": fk, "option": "Value", "total": _r2(total_value), "points": points_value})
        data.append({"filter": fk, "option": "Volume", "total": _r2(total_volume), "points": points_volume})

    y_channels = [k for k, _ in sorted(channel_set.items(), key=lambda x: x[1], reverse=True)]

    axis_by_filter: Dict[str, Dict[str, List[str]]] = {}
    for fk in FILTERS:
        fk_value_block = next((r for r in data if r["filter"] == fk and r["option"] == "Value"), None)
        fk_volume_block = next((r for r in data if r["filter"] == fk and r["option"] == "Volume"), None)
        fk_max_value = max((float(p.get("value", 0.0)) for p in (fk_value_block["points"] if fk_value_block else [])), default=0.0)
        fk_max_volume = max((float(p.get("volume", 0.0)) for p in (fk_volume_block["points"] if fk_volume_block else [])), default=0.0)
        axis_by_filter[fk] = {
            "valueRange": _axis_ranges_equal_fmt(fk_max_value, "value"),
            "volumeRange": _axis_ranges_equal_fmt(fk_max_volume, "volume"),
        }

    return {
        "graphConfig": {
            "title": "Channel",
            "options": ["Value", "Volume"],
            "filters": FILTERS,
            "xAxis": {"label": "Value/Volume", "byFilter": axis_by_filter},
            "yAxis": {"label": "Distribution Channel", "channels": y_channels},
            "fy": "Apr-Mar",
        },
        "data": data,
        "meta": {"dealerId": dealer_id, "asOfDate": str(as_of_d), "distributionChannel": distributionChannel},
    }


def build_subbrand_split(
    con: Any,
    dealer_id: str,
    as_of_d: date,
    ch_list: List[str],
    distributionChannel: str,
) -> Dict[str, Any]:
    value_col, volume_col = _metric_sum_cols()
    ch_filter_sql = f"AND CAST(channel_id AS VARCHAR) IN ({_sql_in_list(ch_list)})" if ch_list else ""

    wins = [windows_for_filter(fk, as_of_d) for fk in FILTERS]
    gmin = min(w.cur_start for w in wins)
    gmax = max(w.cur_end for w in wins)

    def _dsql(d: date) -> str:
        return d.isoformat()

    sum_parts: List[str] = []
    for i, w in enumerate(wins):
        sum_parts.append(
            f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
            f"THEN COALESCE({value_col},0) ELSE 0 END) AS c{i}v"
        )
        sum_parts.append(
            f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
            f"THEN COALESCE({volume_col},0) ELSE 0 END) AS c{i}vol"
        )

    n_f = len(FILTERS)
    having_any = " OR ".join(f"(c{i}v <> 0 OR c{i}vol <> 0)" for i in range(n_f))

    q_all = f"""
    SELECT
      COALESCE(CAST(subbrand_code AS VARCHAR), 'UNKNOWN') AS subbrand_code,
      COALESCE(NULLIF(TRIM(subbrand_name), ''), 'Others') AS subbrand_name,
      {", ".join(sum_parts)}
    FROM {TABLE_SB}
    WHERE dealer_id = ?
      AND invoice_date BETWEEN DATE '{_dsql(gmin)}' AND DATE '{_dsql(gmax)}'
      {ch_filter_sql}
    GROUP BY 1,2
    HAVING {having_any};
    """
    rows = con.execute(q_all, [dealer_id]).fetchall()

    data: List[Dict[str, Any]] = []
    sb_set: Dict[str, float] = {}

    for fi, fk in enumerate(FILTERS):
        base = 2 + 2 * fi
        points_value: List[Dict[str, Any]] = []
        points_volume: List[Dict[str, Any]] = []
        total_value = 0.0
        total_volume = 0.0
        for r in rows:
            sb_code = str(r[0]).replace(".0", "")
            sb_name = _norm_subbrand_name(r[1])
            v = float(r[base] or 0)
            vol = float(r[base + 1] or 0)
            total_value += v
            total_volume += vol
            sb_set[sb_name] = sb_set.get(sb_name, 0.0) + v
            if v != 0:
                points_value.append({"subBrandCode": sb_code, "subBrandName": sb_name, "value": _r2(v)})
            if vol != 0:
                points_volume.append({"subBrandCode": sb_code, "subBrandName": sb_name, "volume": _r2(vol)})
        points_value.sort(key=lambda p: float(p.get("value", 0.0)), reverse=True)
        points_volume.sort(key=lambda p: float(p.get("volume", 0.0)), reverse=True)
        data.append({"filter": fk, "option": "Value", "total": _r2(total_value), "points": points_value})
        data.append({"filter": fk, "option": "Volume", "total": _r2(total_volume), "points": points_volume})

    y_subbrands = [k for k, _ in sorted(sb_set.items(), key=lambda x: x[1], reverse=True)]

    axis_by_filter: Dict[str, Dict[str, List[str]]] = {}
    for fk in FILTERS:
        fk_value_block = next((r for r in data if r["filter"] == fk and r["option"] == "Value"), None)
        fk_volume_block = next((r for r in data if r["filter"] == fk and r["option"] == "Volume"), None)
        fk_max_value = max((float(p.get("value", 0.0)) for p in (fk_value_block["points"] if fk_value_block else [])), default=0.0)
        fk_max_volume = max((float(p.get("volume", 0.0)) for p in (fk_volume_block["points"] if fk_volume_block else [])), default=0.0)
        axis_by_filter[fk] = {
            "valueRange": _axis_ranges_equal_fmt(fk_max_value, "value"),
            "volumeRange": _axis_ranges_equal_fmt(fk_max_volume, "volume"),
        }

    return {
        "graphConfig": {
            "title": "Sales by Sub-Brand",
            "options": ["Value", "Volume"],
            "filters": FILTERS,
            "xAxis": {"label": "Value/Volume", "byFilter": axis_by_filter},
            "yAxis": {"label": "Sub Brand", "categories": y_subbrands},
            "fy": "Apr-Mar",
        },
        "data": data,
        "meta": {"dealerId": dealer_id, "asOfDate": str(as_of_d), "distributionChannel": distributionChannel},
    }


def build_analytics(
    con: Any,
    dealer_id: str,
    as_of_d: date,
    ch_list: List[str],
    distributionChannel: str,
) -> Dict[str, Any]:
    value_col, volume_col = _metric_sum_cols()
    ch_filter_sql = f"AND CAST(channel_id AS VARCHAR) IN ({_sql_in_list(ch_list)})" if ch_list else ""

    wins = [windows_for_filter(fk, as_of_d) for fk in FILTERS]
    gmin = min(min(w.cur_start, w.prev_start) for w in wins)
    gmax = max(max(w.cur_end, w.prev_end) for w in wins)

    def _dsql(d: date) -> str:
        return d.isoformat()

    v_parts: List[str] = []
    vol_parts: List[str] = []
    for w in wins:
        v_parts.append(
            f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
            f"THEN COALESCE({value_col},0) ELSE 0 END)"
        )
        v_parts.append(
            f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.prev_start)}' AND DATE '{_dsql(w.prev_end)}' "
            f"THEN COALESCE({value_col},0) ELSE 0 END)"
        )
    for w in wins:
        vol_parts.append(
            f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.cur_start)}' AND DATE '{_dsql(w.cur_end)}' "
            f"THEN COALESCE({volume_col},0) ELSE 0 END)"
        )
        vol_parts.append(
            f"SUM(CASE WHEN invoice_date BETWEEN DATE '{_dsql(w.prev_start)}' AND DATE '{_dsql(w.prev_end)}' "
            f"THEN COALESCE({volume_col},0) ELSE 0 END)"
        )

    q_an = f"""
    SELECT {", ".join(v_parts + vol_parts)}
    FROM {TABLE_CH}
    WHERE dealer_id = ?
      AND invoice_date BETWEEN DATE '{_dsql(gmin)}' AND DATE '{_dsql(gmax)}'
      {ch_filter_sql}
    """
    row = con.execute(q_an, [dealer_id]).fetchone()
    if row is None:
        row = [0.0] * 20

    out: Dict[str, Dict[str, Any]] = {"Value": {}, "Volume": {}}
    for i, fk in enumerate(FILTERS):
        cur_v = float(row[2 * i] or 0)
        prev_v = float(row[2 * i + 1] or 0)
        out["Value"][fk] = {
            "previous": _r2(prev_v),
            "current": _r2(cur_v),
            "growthPercentage": _r2(_growth_pct(cur_v, prev_v)),
        }
    for i, fk in enumerate(FILTERS):
        cur_vol = float(row[10 + 2 * i] or 0)
        prev_vol = float(row[10 + 2 * i + 1] or 0)
        out["Volume"][fk] = {
            "previous": _r2(prev_vol),
            "current": _r2(cur_vol),
            "growthPercentage": _r2(_growth_pct(cur_vol, prev_vol)),
        }

    return {
        "data": out,
        "meta": {"dealerId": dealer_id, "asOfDate": str(as_of_d), "distributionChannel": distributionChannel},
    }
