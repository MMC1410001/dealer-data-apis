from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


@dataclass(frozen=True)
class GcsSyncConfig:
    enabled: bool
    bucket: str
    prefix: str
    dest_dir: Path
    required_files: tuple[str, ...]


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


def _assert_present(paths: Iterable[Path]) -> None:
    missing = [str(p) for p in paths if not p.exists() or p.stat().st_size <= 0]
    if missing:
        raise RuntimeError(f"Missing/empty required dataset files: {missing}")


def load_gcs_sync_config(processed_dir: Path) -> GcsSyncConfig:
    enabled = _env_bool("GCS_SYNC_ON_START", False)
    bucket = os.getenv("GCS_BUCKET", "").strip()
    prefix = _norm_prefix(os.getenv("GCS_PREFIX", "").strip())
    required = (
        "dealer_day_baseproduct.parquet",
        "dealer_day_category.parquet",
        "dealer_day_channel.parquet",
        "dealer_day_subbrand.parquet",
        "_build_processed_smokecheck.txt",
    )
    return GcsSyncConfig(
        enabled=enabled,
        bucket=bucket,
        prefix=prefix,
        dest_dir=processed_dir,
        required_files=required,
    )


def sync_from_gcs(cfg: GcsSyncConfig) -> None:
    """
    Sync a versioned GCS prefix to a local folder.

    This uses the local `gcloud` CLI, so authentication is handled by the runtime
    (workload identity / service account / ADC), not by app code.
    """
    if not cfg.enabled:
        return
    if not cfg.bucket or not cfg.prefix:
        raise RuntimeError("GCS_SYNC_ON_START=1 but GCS_BUCKET/GCS_PREFIX not set")

    # Stage into a temp dir then atomic swap to avoid partial datasets.
    parent = cfg.dest_dir.resolve().parent
    tmp = parent / (cfg.dest_dir.name + ".tmp_gcs_sync")

    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True, exist_ok=True)

    # Shelling out keeps dependencies light and matches ops workflows.
    import subprocess

    src = f"gs://{cfg.bucket}/{cfg.prefix}"
    cmd = ["gcloud", "storage", "rsync", "-r", src, str(tmp)]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(
            "GCS sync failed.\n"
            f"cmd: {' '.join(cmd)}\n"
            f"stdout:\n{p.stdout}\n"
            f"stderr:\n{p.stderr}\n"
        )

    _assert_present([tmp / f for f in cfg.required_files])

    # Atomic replace of the processed dir (best effort across platforms).
    if cfg.dest_dir.exists():
        shutil.rmtree(cfg.dest_dir)
    tmp.replace(cfg.dest_dir)

