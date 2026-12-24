"""
Batch pipeline: GCS Excel batch → merge into full sales.parquet → build_processed → upload to GCS.

Layout (configurable via env; defaults match historical ``dealer_api/`` prefix):
  gs://BUCKET/dealer_api/all_sales/sales.parquet          — full fact (source of truth)
  gs://BUCKET/dealer_api/incoming_sales_excels/{BATCH_DATE}/*.xlsx
  gs://BUCKET/dealer_api/processed/*.parquet              — serving tables + smokecheck

Run (from repo / container with Application Default Credentials), e.g.:
  set BATCH_DATE=2026-05-08
  set GCS_BUCKET=my-bucket
  set DEALER_API_DATA_ROOT=C:\\path\\to\\dealer_apis   # or rely on repo root
  python -m src.gcs_pipeline
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from google.cloud import storage

# Repo root (parent of src/)
REPO_ROOT = Path(__file__).resolve().parents[1]

BUCKET = os.getenv("GCS_BUCKET", os.getenv("BUCKET", "sales-ml-bucket"))
BATCH_DATE = os.getenv("BATCH_DATE")  # e.g. 2026-05-05

BASE_PREFIX = os.getenv("GCS_DEALER_PREFIX", "dealer_api").strip().strip("/")
SALES_OBJECT = f"{BASE_PREFIX}/all_sales/sales.parquet"
INCOMING_PREFIX = f"{BASE_PREFIX}/incoming_sales_excels"
PROCESSED_PREFIX = f"{BASE_PREFIX}/processed"
ARCHIVE_PREFIX = f"{BASE_PREFIX}/archive_sales_excels"


def main() -> None:
    if not BATCH_DATE:
        raise ValueError("BATCH_DATE env var is required, example: 2026-05-05")

    data_root = Path(os.getenv("DEALER_API_DATA_ROOT", str(REPO_ROOT))).resolve()
    raw_dir = data_root / "data" / "raw"
    new_sales_dir = raw_dir / "new_sales"
    processed_dir = data_root / "data" / "processed"
    for d in (raw_dir, new_sales_dir, processed_dir):
        d.mkdir(parents=True, exist_ok=True)

    client = storage.Client()
    bucket = client.bucket(BUCKET)

    # Full sales fact from GCS
    sales_local = raw_dir / "sales.parquet"
    bucket.blob(SALES_OBJECT).download_to_filename(str(sales_local))

    # Incoming Excel files for this batch
    prefix = f"{INCOMING_PREFIX}/{BATCH_DATE}/"
    excel_blobs = [
        b
        for b in client.list_blobs(BUCKET, prefix=prefix)
        if b.name.lower().endswith((".xlsx", ".xlsm"))
    ]

    if not excel_blobs:
        print(f"No Excel files found under gs://{BUCKET}/{prefix}")
        return

    for blob in excel_blobs:
        blob.download_to_filename(str(new_sales_dir / Path(blob.name).name))

    env = os.environ.copy()
    env["DEALER_API_DATA_ROOT"] = str(data_root)

    cwd = str(REPO_ROOT if (REPO_ROOT / "src").is_dir() else data_root)
    subprocess.run(
        [sys.executable, "-m", "src.sales_merging"],
        cwd=cwd,
        check=True,
        env=env,
    )
    subprocess.run(
        [sys.executable, "-m", "src.build_processed", "--force"],
        cwd=cwd,
        check=True,
        env=env,
    )

    bucket.blob(SALES_OBJECT).upload_from_filename(str(sales_local))

    for fp in sorted(processed_dir.glob("*.parquet")):
        bucket.blob(f"{PROCESSED_PREFIX}/{fp.name}").upload_from_filename(str(fp))

    smoke = processed_dir / "_build_processed_smokecheck.txt"
    if smoke.exists():
        bucket.blob(f"{PROCESSED_PREFIX}/{smoke.name}").upload_from_filename(str(smoke))

    for blob in excel_blobs:
        archive_name = blob.name.replace(INCOMING_PREFIX, ARCHIVE_PREFIX, 1)
        bucket.copy_blob(blob, bucket, new_name=archive_name)
        blob.delete()

    print("Sales merge + aggregation pipeline completed and uploaded to GCS.")


if __name__ == "__main__":
    main()
