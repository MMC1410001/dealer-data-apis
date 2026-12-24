"""
Download processed serving parquets from GCS into a local directory for DuckDB,
with optional periodic refresh so the API picks up new data without redeploys.

Flow
----
1. Batch job uploads merged ``sales.parquet`` + built ``data/processed/*.parquet`` to GCS
   (see ``src/gcs_pipeline.py``).
2. API workers set ``GCS_PROCESSED_ON_START=1`` + ``GCS_BUCKET`` + ``GCS_PREFIX`` so each
   worker downloads the four serving tables (+ smokecheck) into a local cache directory
   and points DuckDB at it.
3. (Optional) ``GCS_PROCESSED_REFRESH_SECONDS`` starts a background thread that polls GCS
   metadata; when any object's ``generation`` changes, it downloads into a new versioned
   directory and atomically swaps the active path. Stale runtime caches are then cleared.

Note: downloading per request would be far too slow; we fetch the full serving set once,
then re-fetch only when GCS generation changes.
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable, Dict, Optional

from google.cloud import storage

from src.config import Paths, paths_from_env

log = logging.getLogger(__name__)

_REQUIRED_FILES: tuple[str, ...] = (
    "dealer_day_baseproduct.parquet",
    "dealer_day_category.parquet",
    "dealer_day_channel.parquet",
    "dealer_day_subbrand.parquet",
    "_build_processed_smokecheck.txt",
)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "")
    if raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def _norm_prefix(p: str) -> str:
    p = (p or "").strip().lstrip("/")
    if p and not p.endswith("/"):
        p += "/"
    return p


def _validate_parquet_magic(fp: Path) -> None:
    if fp.suffix.lower() != ".parquet":
        return
    size = fp.stat().st_size
    if size < 8:
        raise RuntimeError(f"Invalid parquet (too small): {fp}")
    with fp.open("rb") as fh:
        head = fh.read(4)
        fh.seek(-4, 2)
        tail = fh.read(4)
    if head != b"PAR1" or tail != b"PAR1":
        raise RuntimeError(
            f"Not a valid parquet file (wrong magic bytes): {fp} ({size} bytes). "
            "Often this means a Git LFS pointer was copied instead of real data."
        )


def _gcs_client() -> storage.Client:
    return storage.Client()


def _gcs_generation_map(bucket_name: str, prefix: str) -> Dict[str, int]:
    client = _gcs_client()
    bucket = client.bucket(bucket_name)
    out: Dict[str, int] = {}
    for fn in _REQUIRED_FILES:
        blob = bucket.blob(f"{prefix}{fn}")
        if not blob.exists():
            raise RuntimeError(
                f"GCS object missing: gs://{bucket_name}/{prefix}{fn}"
            )
        blob.reload()
        out[fn] = int(blob.generation or 0)
    return out


def _download_to_dir(bucket_name: str, prefix: str, dest_dir: Path) -> None:
    """Download required objects into ``dest_dir`` (creates it), validating parquet magic."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    client = _gcs_client()
    bucket = client.bucket(bucket_name)

    for fn in _REQUIRED_FILES:
        object_name = f"{prefix}{fn}"
        blob = bucket.blob(object_name)
        if not blob.exists():
            raise RuntimeError(f"GCS object missing: gs://{bucket_name}/{object_name}")
        tmp = dest_dir / f"{fn}.tmp"
        blob.download_to_filename(str(tmp))
        _validate_parquet_magic(tmp)
        tmp.replace(dest_dir / fn)


# -----------------------------
# Public API
# -----------------------------

_state_lock = threading.Lock()
_active_dir: Optional[Path] = None
_active_generations: Dict[str, int] = {}
_refresher_started = False


def _gcs_enabled() -> bool:
    return _env_bool("GCS_PROCESSED_ON_START", False)


def _gcs_settings() -> tuple[str, str]:
    bucket = os.getenv("GCS_BUCKET", "").strip()
    prefix = _norm_prefix(os.getenv("GCS_PREFIX", "").strip())
    if not bucket or not prefix:
        raise RuntimeError(
            "GCS_PROCESSED_ON_START=1 requires GCS_BUCKET and GCS_PREFIX"
        )
    return bucket, prefix


def _cache_root() -> Path:
    return Path(
        os.getenv("GCS_PROCESSED_LOCAL_DIR", "/tmp/dealer_api_gcs_cache")
    ).resolve()


def refresh_processed_paths_from_gcs(base: Optional[Paths] = None) -> Paths:
    """
    Initial-load helper: download required objects and return ``Paths`` whose
    ``PROCESSED_DIR`` points at the active versioned directory.
    """
    base = base if base is not None else paths_from_env()
    if not _gcs_enabled():
        return base

    bucket_name, prefix = _gcs_settings()

    versioned = _cache_root() / f"processed-{int(time.time())}"
    _download_to_dir(bucket_name, prefix, versioned)
    generations = _gcs_generation_map(bucket_name, prefix)

    global _active_dir, _active_generations
    with _state_lock:
        _active_dir = versioned
        _active_generations = generations

    log.info("processed parquets loaded from gs://%s/%s into %s", bucket_name, prefix, versioned)
    return replace(base, PROCESSED_DIR=versioned)


def _purge_old_dirs(keep: Path) -> None:
    """Best-effort cleanup of older ``processed-*`` snapshot directories."""
    root = _cache_root()
    if not root.exists():
        return
    for child in root.iterdir():
        if not child.is_dir():
            continue
        if child.name.startswith("processed-") and child.resolve() != keep.resolve():
            try:
                shutil.rmtree(child, ignore_errors=True)
            except OSError:
                pass


def start_background_refresher(
    apply: Callable[[Paths], None],
    *,
    interval_seconds: Optional[float] = None,
) -> Optional[threading.Thread]:
    """
    Spawn (once per process) a daemon thread that polls GCS for new generations and,
    when any required object changes, downloads to a new versioned dir and calls
    ``apply(new_paths)`` so the API can swap and clear caches.

    No-op if GCS sync isn't enabled or interval is 0.
    """
    global _refresher_started
    if not _gcs_enabled():
        return None

    if interval_seconds is None:
        raw = os.getenv("GCS_PROCESSED_REFRESH_SECONDS", "0").strip()
        try:
            interval_seconds = float(raw)
        except ValueError:
            interval_seconds = 0.0
    if interval_seconds <= 0:
        return None

    with _state_lock:
        if _refresher_started:
            return None
        _refresher_started = True

    bucket_name, prefix = _gcs_settings()
    every = float(interval_seconds)

    def _loop() -> None:
        while True:
            try:
                time.sleep(every)
                latest = _gcs_generation_map(bucket_name, prefix)
                with _state_lock:
                    cur = dict(_active_generations)
                if latest == cur:
                    continue

                versioned = _cache_root() / f"processed-{int(time.time())}"
                _download_to_dir(bucket_name, prefix, versioned)

                base = paths_from_env()
                new_paths = replace(base, PROCESSED_DIR=versioned)

                with _state_lock:
                    old = _active_dir
                    globals()["_active_dir"] = versioned
                    globals()["_active_generations"] = latest

                try:
                    apply(new_paths)
                except Exception as e:  # pragma: no cover
                    log.exception("refresh apply() failed: %s", e)

                if old is not None:
                    _purge_old_dirs(versioned)

                log.info(
                    "processed parquets refreshed from GCS into %s (generations=%s)",
                    versioned,
                    latest,
                )
            except Exception as e:  # pragma: no cover
                log.warning("GCS refresh poll failed (will retry): %s", e)

    th = threading.Thread(
        target=_loop, name="gcs-processed-refresher", daemon=True
    )
    th.start()
    log.info("gcs-processed-refresher started (every %.1fs)", every)
    return th
