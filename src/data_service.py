"""
Background Data Service — internal FastAPI app on port 8001.

Responsibilities:
- Owns DuckDB exclusively: loads all 4 parquets as in-memory TABLE objects
- Serves internal endpoints called by the stateless app servers on Redis cache miss
- Hourly background thread: polls GCS for new versioned parquet paths,
  loads into shadow DuckDB, validates, atomically swaps active <-> shadow
- After each swap: warms Redis with hot keys for all dealers x chart endpoints
- Health: last_refresh < 2h = ok, >= 2h = degraded

NOT user-facing. No auth. Bind to internal network only.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import queue
import re
import shutil
import tempfile
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import duckdb
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

load_dotenv()

from src.config import (
    GCS_VERSIONED_PREFIX_TEMPLATE,
    REDIS_CACHE_TTL_SECONDS,
    Paths,
    paths_from_env,
)
from src.metrics import REFRESH_LAG, instrument_app
from src.query_builders import (
    ALLOWED_CATEGORY_NAMES,
    ALLOWED_CHANNEL_IDS,
    ALLOWED_SUBBRAND_NAMES,
    FILTERS,
    TABLE_BASE,
    TABLE_CAT,
    TABLE_CH,
    TABLE_SB,
    _canonicalize_category_filters,
    _canonicalize_subbrand_filters,
    _growth_pct_sql,
    _metric_sum_cols,
    _parse_csv,
    _r2,
    _safe_channel_name,
    _sanitize_for_message,
    _sql_in_list,
    build_analytics,
    build_category_breakdown,
    build_channel_split,
    build_overall_summary,
    build_subbrand_split,
    build_top_products,
)
from src.redis_cache import cache_key, pipeline_warm
from src.utils_time import windows_for_filter

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# DuckDB pool state — one shared in-memory connection, N cursors
# ---------------------------------------------------------------------------
_main_con: Optional[duckdb.DuckDBPyConnection] = None
_cursor_pool: Optional[queue.Queue] = None
_pool_lock = threading.Lock()

_swap_lock = threading.RLock()
_last_refresh_ts: float = 0.0
_active_version: str = ""
_active_parquet_dir: Optional[Path] = None
_known_dealer_ids: Set[str] = set()
_dataset_max_date: Optional[date] = None


def _pool_size() -> int:
    raw = os.getenv("DUCKDB_MAX_CONCURRENT_QUERIES", "16").strip()
    try:
        return max(1, min(64, int(raw)))
    except ValueError:
        return 16


def _init_main_connection(parquet_dir: Path) -> duckdb.DuckDBPyConnection:
    """Load the 4 parquets as in-memory TABLE objects into a single DuckDB connection."""
    con = duckdb.connect(database=":memory:", read_only=False)
    threads = max(1, min(8, int(os.getenv("DUCKDB_THREADS", "4"))))
    mem_limit = os.getenv("DUCKDB_MEMORY_LIMIT", "4GB").strip() or "4GB"
    tmp = os.getenv("DUCKDB_TEMP_DIRECTORY", "").strip()
    if not tmp:
        tmp = os.path.join(tempfile.gettempdir(), "duckdb_ds")
    Path(tmp).mkdir(parents=True, exist_ok=True)
    con.execute(f"PRAGMA threads={threads};")
    con.execute(f"PRAGMA memory_limit='{mem_limit}';")
    con.execute(f"SET temp_directory='{tmp}';")
    con.execute("SET preserve_insertion_order=false;")
    for table, fname in (
        (TABLE_BASE, "dealer_day_baseproduct.parquet"),
        (TABLE_CAT,  "dealer_day_category.parquet"),
        (TABLE_CH,   "dealer_day_channel.parquet"),
        (TABLE_SB,   "dealer_day_subbrand.parquet"),
    ):
        path = (parquet_dir / fname).as_posix()
        con.execute(f"CREATE TABLE {table} AS SELECT * FROM read_parquet('{path}')")
    return con


def _build_cursor_pool(main_con: duckdb.DuckDBPyConnection, size: int) -> queue.Queue:
    pool: queue.Queue = queue.Queue(maxsize=size)
    for _ in range(size):
        pool.put(main_con.cursor())
    return pool


@contextmanager
def _get_cursor():
    """Borrow a pooled DuckDB cursor (bounded concurrent queries)."""
    assert _cursor_pool is not None
    cur = _cursor_pool.get()
    try:
        yield cur
    finally:
        _cursor_pool.put(cur)


def _load_active(parquet_dir: Path) -> None:
    global _main_con, _cursor_pool, _last_refresh_ts, _active_parquet_dir
    log.info("Loading parquets from %s into DuckDB in-memory tables...", parquet_dir)
    new_con = _init_main_connection(parquet_dir)
    new_pool = _build_cursor_pool(new_con, _pool_size())
    with _swap_lock:
        old_con = _main_con
        _main_con = new_con
        _cursor_pool = new_pool
        _last_refresh_ts = time.monotonic()
        _active_parquet_dir = parquet_dir
    if old_con is not None:
        try:
            old_con.close()
        except Exception:
            pass
    log.info("DuckDB load complete from %s", parquet_dir)


def _refresh_known_dealers() -> None:
    global _known_dealer_ids, _dataset_max_date
    with _get_cursor() as cur:
        rows = cur.execute(f"SELECT DISTINCT dealer_id FROM {TABLE_BASE}").fetchall()
        _known_dealer_ids = {str(r[0]) for r in rows if r[0] is not None}
        max_d = cur.execute(f"SELECT MAX(invoice_date) FROM {TABLE_CH}").fetchone()[0]
    if max_d is not None:
        if isinstance(max_d, datetime):
            _dataset_max_date = max_d.date()
        elif isinstance(max_d, date):
            _dataset_max_date = max_d
        else:
            try:
                _dataset_max_date = datetime.strptime(str(max_d)[:10], "%Y-%m-%d").date()
            except Exception:
                _dataset_max_date = date.today()
    log.info("Known dealers: %d, dataset max date: %s", len(_known_dealer_ids), _dataset_max_date)


def _validate_shadow(con: duckdb.DuckDBPyConnection) -> None:
    for table in (TABLE_BASE, TABLE_CAT, TABLE_CH, TABLE_SB):
        count = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        if count == 0:
            raise RuntimeError(f"Shadow validation failed: table {table} is empty")
    log.info("Shadow DuckDB validated successfully")


# ---------------------------------------------------------------------------
# GCS versioned path polling
# ---------------------------------------------------------------------------
_GCS_CACHE_ROOT = Path(tempfile.gettempdir()) / "dealer_ds_gcs"

_REQUIRED_FILES = (
    "dealer_day_baseproduct.parquet",
    "dealer_day_category.parquet",
    "dealer_day_channel.parquet",
    "dealer_day_subbrand.parquet",
)


def _validate_parquet_magic(fp: Path) -> None:
    size = fp.stat().st_size
    if size < 8:
        raise RuntimeError(f"Invalid parquet (too small): {fp}")
    with fp.open("rb") as fh:
        head = fh.read(4)
        fh.seek(-4, 2)
        tail = fh.read(4)
    if head != b"PAR1" or tail != b"PAR1":
        raise RuntimeError(f"Not a valid parquet file: {fp} ({size} bytes)")


def _poll_for_new_version() -> Optional[Path]:
    """
    List GCS blobs under the versioned prefix, find the latest version,
    compare to current active version, download if newer.
    Returns the shadow directory path or None.
    """
    gcs_bucket = os.getenv("GCS_BUCKET", "").strip()
    if not gcs_bucket:
        return None
    try:
        from google.cloud import storage as gcs
        client = gcs.Client()
        bucket = client.bucket(gcs_bucket)
        blobs = list(bucket.list_blobs(prefix="dealer_api/processed/v="))
        versions: Set[str] = set()
        for blob in blobs:
            m = re.search(r"v=(\d{4}-\d{2}-\d{2}-\d{2})", blob.name)
            if m:
                versions.add(m.group(1))
        if not versions:
            return None
        latest = max(versions)
        if latest == _active_version:
            return None
        log.info("New parquet version detected: %s (current: %s)", latest, _active_version)
        prefix = GCS_VERSIONED_PREFIX_TEMPLATE.format(version=latest)
        shadow_dir = _GCS_CACHE_ROOT / f"processed-{latest}"
        shadow_dir.mkdir(parents=True, exist_ok=True)
        for fname in _REQUIRED_FILES:
            blob_name = prefix + fname
            dest = shadow_dir / fname
            blob = bucket.blob(blob_name)
            blob.download_to_filename(str(dest))
            _validate_parquet_magic(dest)
        log.info("Downloaded version %s to %s", latest, shadow_dir)
        return shadow_dir
    except Exception as exc:
        log.exception("GCS poll failed: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Cache warming
# ---------------------------------------------------------------------------

async def _warm_redis_after_refresh() -> None:
    """Push hot keys for all dealers x 6 chart endpoints to Redis."""
    if not _known_dealer_ids or _dataset_max_date is None:
        return
    as_of = _dataset_max_date
    endpoints = [
        ("overall-summary", lambda con, d: build_overall_summary(con, d, as_of, [], "All")),
        ("top-products",    lambda con, d: build_top_products(con, d, as_of, [], "All", 5)),
        ("category-breakdown", lambda con, d: build_category_breakdown(con, d, as_of, [], "All")),
        ("channel-split",   lambda con, d: build_channel_split(con, d, as_of, [], "All")),
        ("subbrand-split",  lambda con, d: build_subbrand_split(con, d, as_of, [], "All")),
        ("analytics",       lambda con, d: build_analytics(con, d, as_of, [], "All")),
    ]
    batch: List[Tuple[str, str]] = []
    dealer_list = list(_known_dealer_ids)
    for i, dealer_id in enumerate(dealer_list):
        for ep_name, builder in endpoints:
            try:
                with _get_cursor() as cur:
                    result = builder(cur, dealer_id)
                key = cache_key(ep_name, dealer_id, str(as_of), "All")
                batch.append((key, json.dumps(result)))
            except Exception as exc:
                log.warning("Warm skip %s/%s: %s", dealer_id, ep_name, exc)
        if len(batch) >= 50:
            await pipeline_warm(batch)
            batch.clear()
            await asyncio.sleep(0.1)
    if batch:
        await pipeline_warm(batch)
    log.info("Redis warm complete: %d dealers x %d endpoints", len(dealer_list), len(endpoints))


# ---------------------------------------------------------------------------
# Background refresh loop
# ---------------------------------------------------------------------------

def _refresh_loop() -> None:
    global _active_version
    interval = int(os.getenv("DATA_REFRESH_INTERVAL_SECONDS", "3600"))
    log.info("Refresh loop started, interval=%ds", interval)
    while True:
        time.sleep(interval)
        try:
            shadow_dir = _poll_for_new_version()
            if shadow_dir is None:
                log.debug("No new parquet version found")
                continue
            new_main = _init_main_connection(shadow_dir)
            _validate_shadow(new_main)
            new_pool = _build_cursor_pool(new_main, _pool_size())
            with _swap_lock:
                old_con = _main_con
                globals()["_main_con"] = new_main
                globals()["_cursor_pool"] = new_pool
                globals()["_last_refresh_ts"] = time.monotonic()
                # Extract version from shadow_dir name
                m = re.search(r"processed-(\d{4}-\d{2}-\d{2}-\d{2})", str(shadow_dir))
                if m:
                    _active_version = m.group(1)
            if old_con is not None:
                try:
                    old_con.close()
                except Exception:
                    pass
            _refresh_known_dealers()
            REFRESH_LAG.set(0)
            log.info("Data refresh complete, version=%s", _active_version)
            # Clean up old shadow dirs
            try:
                for d in _GCS_CACHE_ROOT.iterdir():
                    if d.is_dir() and str(d) != str(shadow_dir):
                        shutil.rmtree(d, ignore_errors=True)
            except Exception:
                pass
            asyncio.run(_warm_redis_after_refresh())
        except Exception as exc:
            log.exception("Refresh loop error: %s", exc)


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------

@asynccontextmanager
async def _lifespan(app: FastAPI):
    paths = paths_from_env()
    _load_active(paths.PROCESSED_DIR)
    _refresh_known_dealers()
    threading.Thread(target=_refresh_loop, daemon=True).start()
    yield
    if _main_con is not None:
        try:
            _main_con.close()
        except Exception:
            pass


internal_app = FastAPI(
    title="Dealer Data Service (Internal)",
    version="1.0.0",
    lifespan=_lifespan,
    docs_url="/internal/docs",
    openapi_url="/internal/openapi.json",
)

instrument_app(internal_app)


# ---------------------------------------------------------------------------
# Date resolution helper
# ---------------------------------------------------------------------------

def _resolve_as_of(asOfDate: Optional[str]) -> date:
    if _dataset_max_date is None:
        return date.today()
    max_d = _dataset_max_date
    if not asOfDate:
        return max_d
    try:
        d = datetime.strptime(asOfDate, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=422, detail="asOfDate must be YYYY-MM-DD")
    return d if d <= max_d else max_d


def _assert_dealer(dealer_id: str) -> None:
    if dealer_id not in _known_dealer_ids:
        raise HTTPException(
            status_code=404,
            detail={"errorCode": "DEALER_NOT_FOUND", "message": f"Dealer '{dealer_id}' not found"},
        )


# ---------------------------------------------------------------------------
# Internal endpoints
# ---------------------------------------------------------------------------

@internal_app.get("/internal/health")
def health():
    age = time.monotonic() - _last_refresh_ts if _last_refresh_ts > 0 else float("inf")
    status = "ok" if age < 7200 else "degraded"
    refresh_iso = (
        datetime.utcfromtimestamp(time.time() - age).isoformat() + "Z"
        if _last_refresh_ts > 0
        else None
    )
    REFRESH_LAG.set(age if age != float("inf") else 0)
    return {
        "status": status,
        "last_refresh_iso": refresh_iso,
        "last_refresh_age_seconds": round(age, 1) if age != float("inf") else None,
        "active_version": _active_version or "local",
        "dealer_count": len(_known_dealer_ids),
        "maxInvoiceDate": str(_dataset_max_date) if _dataset_max_date else None,
    }


@internal_app.get("/internal/dealers/{dealer_id}/exists")
def dealer_exists(dealer_id: str):
    return {"exists": dealer_id in _known_dealer_ids}


@internal_app.get("/internal/dealers/{dealer_id}/sales/overall-summary")
def overall_summary(
    dealer_id: str,
    asOfDate: Optional[str] = Query(None),
    distributionChannel: str = Query("All"),
):
    _assert_dealer(dealer_id)
    as_of_d = _resolve_as_of(asOfDate)
    ch_list = _parse_csv(distributionChannel)
    with _get_cursor() as cur:
        return build_overall_summary(cur, dealer_id, as_of_d, ch_list, distributionChannel)


@internal_app.get("/internal/dealers/{dealer_id}/sales/top-products")
def top_products(
    dealer_id: str,
    asOfDate: Optional[str] = Query(None),
    limit: int = Query(5, ge=1, le=50),
    distributionChannel: str = Query("All"),
):
    _assert_dealer(dealer_id)
    as_of_d = _resolve_as_of(asOfDate)
    ch_list = _parse_csv(distributionChannel)
    with _get_cursor() as cur:
        return build_top_products(cur, dealer_id, as_of_d, ch_list, distributionChannel, limit)


@internal_app.get("/internal/dealers/{dealer_id}/sales/category-breakdown")
def category_breakdown(
    dealer_id: str,
    asOfDate: Optional[str] = Query(None),
    distributionChannel: str = Query("All"),
):
    _assert_dealer(dealer_id)
    as_of_d = _resolve_as_of(asOfDate)
    ch_list = _parse_csv(distributionChannel)
    with _get_cursor() as cur:
        return build_category_breakdown(cur, dealer_id, as_of_d, ch_list, distributionChannel)


@internal_app.get("/internal/dealers/{dealer_id}/sales/channel-split")
def channel_split(
    dealer_id: str,
    asOfDate: Optional[str] = Query(None),
    distributionChannel: str = Query("All"),
):
    _assert_dealer(dealer_id)
    as_of_d = _resolve_as_of(asOfDate)
    ch_list = _parse_csv(distributionChannel)
    with _get_cursor() as cur:
        return build_channel_split(cur, dealer_id, as_of_d, ch_list, distributionChannel)


@internal_app.get("/internal/dealers/{dealer_id}/sales/subbrand-split")
def subbrand_split(
    dealer_id: str,
    asOfDate: Optional[str] = Query(None),
    distributionChannel: str = Query("All"),
):
    _assert_dealer(dealer_id)
    as_of_d = _resolve_as_of(asOfDate)
    ch_list = _parse_csv(distributionChannel)
    with _get_cursor() as cur:
        return build_subbrand_split(cur, dealer_id, as_of_d, ch_list, distributionChannel)


@internal_app.get("/internal/dealers/{dealer_id}/sales/analytics")
def analytics(
    dealer_id: str,
    asOfDate: Optional[str] = Query(None),
    distributionChannel: str = Query("All"),
):
    _assert_dealer(dealer_id)
    as_of_d = _resolve_as_of(asOfDate)
    ch_list = _parse_csv(distributionChannel)
    with _get_cursor() as cur:
        return build_analytics(cur, dealer_id, as_of_d, ch_list, distributionChannel)


@internal_app.get("/internal/dealers/{dealer_id}/sales/products/search")
def product_search(
    dealer_id: str,
    periodType: str = Query("MTD"),
    asOfDate: Optional[str] = Query(None),
    startDate: Optional[str] = Query(None),
    endDate: Optional[str] = Query(None),
    category: str = Query("All"),
    subBrand: str = Query("All"),
    distributionChannel: str = Query("All"),
    sortBy: str = Query("value"),
    sortOrder: str = Query("desc"),
    downloadReport: bool = Query(False),
    page: int = Query(0, ge=0),
    pageSize: int = Query(25, ge=1, le=200),
):
    _assert_dealer(dealer_id)
    as_of_d = _resolve_as_of(asOfDate)
    p = (periodType or "").upper().strip()
    value_col, volume_col = _metric_sum_cols()

    def _bad(error_code: str, message: str, *, hint: str = "", details: Optional[Dict] = None):
        payload: Dict[str, Any] = {"errorCode": error_code, "message": message}
        if hint:
            payload["hint"] = hint
        if details:
            payload["details"] = details
        raise HTTPException(status_code=422, detail=payload)

    if p == "CUSTOM":
        if not startDate or not endDate:
            _bad("CUSTOM_DATES_REQUIRED", "startDate and endDate are required for periodType=CUSTOM",
                 hint="Example: periodType=CUSTOM&startDate=2025-10-01&endDate=2025-10-31",
                 details={"startDate": startDate, "endDate": endDate})
        try:
            cur_start = datetime.strptime(startDate, "%Y-%m-%d").date()
            cur_end = datetime.strptime(endDate, "%Y-%m-%d").date()
        except ValueError:
            _bad("INVALID_DATE_FORMAT", "startDate/endDate must be YYYY-MM-DD",
                 details={"startDate": startDate, "endDate": endDate})
        if cur_start > cur_end:
            _bad("INVALID_DATE_RANGE", "startDate cannot be after endDate",
                 details={"startDate": str(cur_start), "endDate": str(cur_end)})

        def _shift_yoy(d: date) -> date:
            try:
                return date(d.year - 1, d.month, d.day)
            except ValueError:
                return date(d.year - 1, d.month, 28)

        class _W:
            def __init__(self, cs: date, ce: date, ps: date, pe: date):
                self.cur_start, self.cur_end, self.prev_start, self.prev_end = cs, ce, ps, pe

        w = _W(cur_start, cur_end, _shift_yoy(cur_start), _shift_yoy(cur_end))
    else:
        if p not in {"MTD", "YTD", "QTD", "PREVIOUS MONTH", "PREVIOUS QUARTER"}:
            _bad("UNSUPPORTED_PERIOD", f"Unsupported periodType: {periodType}",
                 hint="Allowed: MTD,YTD,QTD,PREVIOUS MONTH,PREVIOUS QUARTER,CUSTOM",
                 details={"periodType": periodType})
        w = windows_for_filter(p, as_of_d)

    categories = _parse_csv(category)
    subbrands = _parse_csv(subBrand)
    channels = _parse_csv(distributionChannel)

    def _validate_requested(requested: List[str], valid: List[str], field: str):
        if not requested:
            return
        valid_lc = {v.lower() for v in valid}
        bad = [x for x in requested if x.lower() not in valid_lc]
        if bad:
            bad_safe = [_sanitize_for_message(x) for x in bad]
            _bad("INVALID_FILTER_VALUE", f"Invalid value(s) for {field}: {', '.join(bad_safe)}",
                 hint=f"Use values from filters.{field} in the response.",
                 details={"field": field, "invalid": bad_safe, "validSample": valid[:50]})

    with _get_cursor() as cur:
        q_valid = f"""
        SELECT
          ARRAY_AGG(DISTINCT COALESCE(category_name, 'Unknown') ORDER BY COALESCE(category_name, 'Unknown')) AS categories,
          ARRAY_AGG(DISTINCT COALESCE(subbrand_name, 'Others')  ORDER BY COALESCE(subbrand_name, 'Others'))  AS subbrands,
          ARRAY_AGG(DISTINCT CAST(channel_id AS VARCHAR)        ORDER BY CAST(channel_id AS VARCHAR))        AS channels
        FROM {TABLE_BASE}
        WHERE dealer_id = ?;
        """
        valid_row = cur.execute(q_valid, [dealer_id]).fetchone()
        if valid_row is None or (valid_row[0] is None and valid_row[1] is None and valid_row[2] is None):
            _bad("DEALER_NOT_FOUND_OR_NO_DATA", "No data found for this dealer_id.",
                 details={"dealerId": dealer_id})
        cats, sbs, chs = valid_row
        valid_categories = list(cats or [])
        valid_subbrands = list(sbs or [])
        valid_channels = [str(c).replace(".0", "").strip() for c in list(chs or [])]

        response_filters = {
            "category": ["All"] + valid_categories,
            "subBrand": ["All"] + valid_subbrands,
            "channel": ["All"] + valid_channels,
        }

        _validate_requested(categories, ALLOWED_CATEGORY_NAMES, "category")
        if categories:
            categories = _canonicalize_category_filters(categories)
        _validate_requested(subbrands, ALLOWED_SUBBRAND_NAMES, "subBrand")
        if subbrands:
            subbrands = _canonicalize_subbrand_filters(subbrands)
        _validate_requested(channels, ALLOWED_CHANNEL_IDS, "channel")

        sort_dir = "ASC" if sortOrder == "asc" else "DESC"
        sort_col = {"value": "cur_value", "volume": "cur_volume", "growth": "growth_pct"}.get(sortBy, "cur_value")
        offset = page * pageSize

        gmin = min(w.cur_start, w.prev_start)
        gmax = max(w.cur_end, w.prev_end)
        dim_sql = ""
        if categories:
            dim_sql += f" AND COALESCE(category_name,'Unknown') IN ({_sql_in_list(categories)})"
        if subbrands:
            dim_sql += f" AND COALESCE(subbrand_name,'Others') IN ({_sql_in_list(subbrands)})"
        if channels:
            dim_sql += f" AND CAST(channel_id AS VARCHAR) IN ({_sql_in_list([str(x) for x in channels])})"

        def _ds(d: date) -> str:
            return d.isoformat()

        base_cte = f"""
        base AS (
          SELECT
            CAST(invoice_date AS DATE) AS invoice_date,
            COALESCE(CAST(baseproduct_id AS VARCHAR), 'UNKNOWN') AS productCode,
            COALESCE(baseproduct_name, 'Unknown')               AS productName,
            COALESCE(category_code, 'UNKNOWN')                  AS categoryCode,
            COALESCE(category_name, 'Unknown')                  AS categoryName,
            COALESCE(subbrand_code, 'UNKNOWN')                  AS subBrandCode,
            COALESCE(subbrand_name, 'Others')                   AS subBrandName,
            channel_id                                          AS channel_id_raw,
            CAST(channel_id AS VARCHAR)                         AS distributionChannel,
            COALESCE({value_col}, 0)                            AS v,
            COALESCE({volume_col}, 0)                           AS vol
          FROM {TABLE_BASE}
          WHERE dealer_id = ?
            AND invoice_date BETWEEN DATE '{_ds(gmin)}' AND DATE '{_ds(gmax)}'
            {dim_sql}
        )"""

        q_count = f"""
        WITH {base_cte},
        cur_codes AS (SELECT DISTINCT productCode FROM base WHERE invoice_date BETWEEN DATE '{_ds(w.cur_start)}' AND DATE '{_ds(w.cur_end)}'),
        prev_codes AS (SELECT DISTINCT productCode FROM base WHERE invoice_date BETWEEN DATE '{_ds(w.prev_start)}' AND DATE '{_ds(w.prev_end)}'),
        universe AS (SELECT productCode FROM cur_codes UNION SELECT productCode FROM prev_codes)
        SELECT COUNT(*) FROM universe;
        """
        total_rows = int(cur.execute(q_count, [dealer_id]).fetchone()[0] or 0)
        total_pages = int(math.ceil(total_rows / pageSize)) if pageSize > 0 else 0
        max_safe_offset = int(os.getenv("MAX_SAFE_OFFSET", "1000000"))
        is_out_of_bounds = total_rows == 0 or offset >= total_rows
        if not downloadReport and (is_out_of_bounds or offset > max_safe_offset):
            return _empty_search_response(
                p, response_filters, page, pageSize, total_rows, total_pages,
                w, dealer_id, as_of_d, periodType, asOfDate, startDate, endDate,
                category, subBrand, distributionChannel, sortBy, sortOrder,
                downloadReport, categories, subbrands, channels,
            )

        limit_offset_sql = "" if downloadReport else f"LIMIT {int(pageSize)} OFFSET {int(offset)}"
        q = f"""
        WITH {base_cte},
        cur AS (
          SELECT productCode, productName, categoryCode, categoryName, subBrandCode, subBrandName, distributionChannel,
                 SUM(v) AS cur_value, SUM(vol) AS cur_volume
          FROM base WHERE invoice_date BETWEEN DATE '{_ds(w.cur_start)}' AND DATE '{_ds(w.cur_end)}'
          GROUP BY 1,2,3,4,5,6,7
        ),
        prev AS (
          SELECT productCode, MAX(productName) AS productName, MAX(categoryCode) AS categoryCode,
                 MAX(categoryName) AS categoryName, MAX(subBrandCode) AS subBrandCode,
                 MAX(subBrandName) AS subBrandName,
                 CAST(MAX(channel_id_raw) AS VARCHAR) AS distributionChannel,
                 SUM(v) AS prev_value, SUM(vol) AS prev_volume
          FROM base WHERE invoice_date BETWEEN DATE '{_ds(w.prev_start)}' AND DATE '{_ds(w.prev_end)}'
          GROUP BY 1
        ),
        universe AS (SELECT productCode FROM cur UNION SELECT productCode FROM prev),
        joined AS (
          SELECT u.productCode,
                 COALESCE(c.productName, p.productName, 'Unknown') AS productName,
                 COALESCE(c.categoryCode, p.categoryCode, 'UNKNOWN') AS categoryCode,
                 COALESCE(c.categoryName, p.categoryName, 'Unknown') AS categoryName,
                 COALESCE(c.subBrandCode, p.subBrandCode, 'UNKNOWN') AS subBrandCode,
                 COALESCE(c.subBrandName, p.subBrandName, 'Others') AS subBrandName,
                 COALESCE(c.distributionChannel, p.distributionChannel, 'UNKNOWN') AS distributionChannel,
                 COALESCE(c.cur_value, 0) AS cur_value, COALESCE(c.cur_volume, 0) AS cur_volume,
                 COALESCE(p.prev_value, 0) AS prev_value, COALESCE(p.prev_volume, 0) AS prev_volume,
                 {_growth_pct_sql("c.cur_value", "p.prev_value")} AS growth_pct
          FROM universe u LEFT JOIN cur c USING (productCode) LEFT JOIN prev p USING (productCode)
        ),
        counts AS (SELECT COUNT(*)::BIGINT AS c FROM joined),
        totals AS (
          SELECT COALESCE(SUM(v), 0) AS total_value, COALESCE(SUM(vol), 0) AS total_volume
          FROM base WHERE invoice_date BETWEEN DATE '{_ds(w.cur_start)}' AND DATE '{_ds(w.cur_end)}'
        )
        SELECT j.productCode, j.productName, j.categoryCode, j.categoryName, j.subBrandCode, j.subBrandName,
               j.distributionChannel, j.cur_value, j.cur_volume, j.prev_value, j.prev_volume, j.growth_pct,
               cnt.c AS __total_rows, t.total_value AS __total_value, t.total_volume AS __total_volume
        FROM joined j CROSS JOIN counts cnt CROSS JOIN totals t
        ORDER BY {sort_col} {sort_dir} NULLS LAST
        {limit_offset_sql};
        """
        rows = cur.execute(q, [dealer_id]).fetchall()

    totals = {"value": _r2(rows[0][-2]), "volume": _r2(rows[0][-1])} if rows else {"value": 0.0, "volume": 0.0}
    data: List[Dict[str, Any]] = []
    for (pCode, pName, catCode, catName, sbCode, sbName, rowCh, curV, curVol, prevV, prevVol, growPct, *_) in rows:
        data.append({
            "productCode": str(pCode),
            "productName": str(pName),
            "categoryCode": str(catCode).replace(".0", ""),
            "categoryName": str(catName),
            "subBrandCode": str(sbCode).replace(".0", ""),
            "subBrandName": str(sbName),
            "distributionChannel": str(rowCh),
            "distributionChannelName": _safe_channel_name(rowCh),
            "value": _r2(curV),
            "volume": _r2(curVol),
            "uom": "Ltrs",
            "previousValue": _r2(prevV),
            "previousVolume": _r2(prevVol),
            "growth": _r2(growPct),
        })

    return {
        "periodType": p,
        "filters": response_filters,
        "outputColumns": ["productCode", "productName", "growth", "value", "volume", "uom",
                          "previousValue", "previousVolume", "categoryCode", "categoryName",
                          "subBrandCode", "subBrandName", "distributionChannel", "distributionChannelName"],
        "pagination": {
            "page": page if not downloadReport else 0,
            "pageSize": pageSize if not downloadReport else total_rows,
            "totalRows": total_rows,
            "totalPages": total_pages if not downloadReport else (1 if total_rows > 0 else 0),
            "hasNext": (not downloadReport) and (page + 1 < total_pages),
            "hasPrev": (not downloadReport) and (page > 0),
        },
        "window": {
            "current": {"start": str(w.cur_start), "end": str(w.cur_end)},
            "comparison": {"start": str(w.prev_start), "end": str(w.prev_end)},
            "comparisonType": "YoY",
        },
        "data": data,
        "totals": totals,
        "meta": {
            "dealerId": dealer_id, "asOfDate": str(as_of_d),
            "requested": {
                "periodType": periodType, "asOfDate": asOfDate,
                "startDate": startDate, "endDate": endDate,
                "category": category, "subBrand": subBrand,
                "channel": distributionChannel,
                "sortBy": sortBy, "sortOrder": sortOrder,
                "downloadReport": downloadReport, "page": page, "pageSize": pageSize,
            },
            "parsed": {"category": categories, "subBrand": subbrands, "channel": channels},
        },
    }


def _empty_search_response(
    p, response_filters, page, pageSize, total_rows, total_pages,
    w, dealer_id, as_of_d, periodType, asOfDate, startDate, endDate,
    category, subBrand, distributionChannel, sortBy, sortOrder,
    downloadReport, categories, subbrands, channels,
) -> Dict[str, Any]:
    return {
        "periodType": p,
        "filters": response_filters,
        "outputColumns": ["productCode", "productName", "growth", "value", "volume", "uom",
                          "previousValue", "previousVolume", "categoryCode", "categoryName",
                          "subBrandCode", "subBrandName", "distributionChannel", "distributionChannelName"],
        "pagination": {
            "page": page, "pageSize": pageSize,
            "totalRows": total_rows, "totalPages": total_pages,
            "hasNext": False, "hasPrev": page > 0,
        },
        "window": {
            "current": {"start": str(w.cur_start), "end": str(w.cur_end)},
            "comparison": {"start": str(w.prev_start), "end": str(w.prev_end)},
            "comparisonType": "YoY",
        },
        "data": [],
        "totals": {"value": 0.0, "volume": 0.0},
        "meta": {
            "dealerId": dealer_id, "asOfDate": str(as_of_d),
            "requested": {
                "periodType": periodType, "asOfDate": asOfDate,
                "startDate": startDate, "endDate": endDate,
                "category": category, "subBrand": subBrand,
                "channel": distributionChannel,
                "sortBy": sortBy, "sortOrder": sortOrder,
                "downloadReport": downloadReport, "page": page, "pageSize": pageSize,
            },
            "parsed": {"category": categories, "subBrand": subbrands, "channel": channels},
        },
    }
