from __future__ import annotations

"""
utils_time.py

Defines time windows for business filters using Apr-Mar fiscal year.

Filters supported:
- MTD: Month-to-date (from month start to as_of date)
- QTD: Quarter-to-date (from fiscal quarter start to as_of date)
- YTD: Year-to-date (from fiscal year start to as_of date)
- PREVIOUS MONTH: full previous calendar month (YoY comparison: same month last year)
- PREVIOUS QUARTER: full previous fiscal quarter (YoY comparison: same quarter last year)

Fiscal year:
- Apr-Mar
- Q1: Apr-Jun, Q2: Jul-Sep, Q3: Oct-Dec, Q4: Jan-Mar
"""

from dataclasses import dataclass
from datetime import date, timedelta
from calendar import monthrange
from typing import Tuple


FY_START_MONTH = 4
FY_START_DAY = 1


@dataclass(frozen=True)
class Windows:
    cur_start: date
    cur_end: date
    prev_start: date
    prev_end: date


def _clamp_day(y: int, m: int, d: int) -> int:
    return min(d, monthrange(y, m)[1])


def _shift_year_safe(d: date, years: int) -> date:
    """Shift by years while clamping invalid dates (e.g., Feb 29)."""
    return date(d.year + years, d.month, _clamp_day(d.year + years, d.month, d.day))


def month_start(d: date) -> date:
    return date(d.year, d.month, 1)


def month_end(d: date) -> date:
    return date(d.year, d.month, monthrange(d.year, d.month)[1])


def fiscal_year_start(d: date) -> date:
    """Fiscal year starts on Apr 1."""
    if (d.month, d.day) >= (FY_START_MONTH, FY_START_DAY):
        return date(d.year, FY_START_MONTH, FY_START_DAY)
    return date(d.year - 1, FY_START_MONTH, FY_START_DAY)


def fiscal_quarter_start(d: date) -> date:
    """Return fiscal quarter start for date d."""
    fy_start = fiscal_year_start(d)
    offset_months = (d.year - fy_start.year) * 12 + (d.month - fy_start.month)
    q_index = offset_months // 3  # 0..3

    start_month = fy_start.month + q_index * 3
    start_year = fy_start.year
    while start_month > 12:
        start_month -= 12
        start_year += 1
    return date(start_year, start_month, 1)


def prev_month_window_yoy(as_of: date) -> Windows:
    """
    PREVIOUS MONTH:
    - current: full previous calendar month
    - previous: same calendar month last year
    """
    first_this_month = month_start(as_of)
    last_prev_month = first_this_month - timedelta(days=1)

    cur_start = month_start(last_prev_month)
    cur_end = month_end(last_prev_month)

    prev_start = date(cur_start.year - 1, cur_start.month, 1)
    prev_end = date(cur_end.year - 1, cur_end.month, monthrange(cur_end.year - 1, cur_end.month)[1])

    return Windows(cur_start, cur_end, prev_start, prev_end)


def prev_quarter_window_yoy(as_of: date) -> Windows:
    """
    PREVIOUS QUARTER:
    - current: full previous fiscal quarter (Apr-Mar fiscal quarters)
    - previous: same fiscal quarter last year
    """
    cur_q_start = fiscal_quarter_start(as_of)
    prev_q_end = cur_q_start - timedelta(days=1)
    prev_q_start = fiscal_quarter_start(prev_q_end)

    cur_start = prev_q_start
    cur_end = prev_q_end

    prev_start = _shift_year_safe(cur_start, -1)
    prev_end = _shift_year_safe(cur_end, -1)

    return Windows(cur_start, cur_end, prev_start, prev_end)


def same_range_last_year(start: date, end: date) -> Tuple[date, date]:
    """Same [start,end] window shifted back by 1 year (safe clamp)."""
    return _shift_year_safe(start, -1), _shift_year_safe(end, -1)


def windows_for_filter(filter_name: str, as_of: date) -> Windows:
    """
    Main entrypoint used by APIs.

    Returns:
      Windows(cur_start, cur_end, prev_start, prev_end)
    where previous window follows the NEW business rule:
    - MTD/QTD/YTD: CY window vs PY window (same window last year)
    - PREVIOUS MONTH: previous calendar month vs same month last year
    - PREVIOUS QUARTER: previous fiscal quarter vs same quarter last year
    """
    f = filter_name.upper()

    if f == "MTD":
        cur_start = month_start(as_of)
        cur_end = as_of
        prev_start, prev_end = same_range_last_year(cur_start, cur_end)
        return Windows(cur_start, cur_end, prev_start, prev_end)

    if f == "YTD":
        cur_start = fiscal_year_start(as_of)
        cur_end = as_of
        prev_start, prev_end = same_range_last_year(cur_start, cur_end)
        return Windows(cur_start, cur_end, prev_start, prev_end)

    if f == "QTD":
        cur_start = fiscal_quarter_start(as_of)
        cur_end = as_of
        prev_start, prev_end = same_range_last_year(cur_start, cur_end)
        return Windows(cur_start, cur_end, prev_start, prev_end)

    if f in ("PREVIOUS MONTH", "LAST_MONTH"):
        return prev_month_window_yoy(as_of)

    if f in ("PREVIOUS QUARTER", "LAST_QUARTER"):
        return prev_quarter_window_yoy(as_of)

    raise ValueError(f"Unknown filter: {filter_name}")
