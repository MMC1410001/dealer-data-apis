from pathlib import Path
import os
import shutil
import subprocess
from google.cloud import storage

BUCKET = os.getenv("BUCKET", "sales-ml-bucket")
BATCH_DATE = os.getenv("BATCH_DATE")  # e.g. 2026-05-05

BASE_PREFIX = "dealer_api"
SALES_OBJECT = f"{BASE_PREFIX}/all_sales/sales.parquet"
INCOMING_PREFIX = f"{BASE_PREFIX}/incoming_sales_excels"
PROCESSED_PREFIX = f"{BASE_PREFIX}/processed"
ARCHIVE_PREFIX = f"{BASE_PREFIX}/archive_sales_excels"

LOCAL_ROOT = Path("/tmp/dealer_api")
RAW_DIR = LOCAL_ROOT / "data" / "raw"
NEW_SALES_DIR = RAW_DIR / "new_sales"
PROCESSED_DIR = LOCAL_ROOT / "data" / "processed"


def main():
    if not BATCH_DATE:
        raise ValueError("BATCH_DATE env var is required, example: 2026-05-05")

    client = storage.Client()
    bucket = client.bucket(BUCKET)

    shutil.rmtree(LOCAL_ROOT, ignore_errors=True)
    NEW_SALES_DIR.mkdir(parents=True, exist_ok=True)
    PROCESSED_DIR.mkdir(parents=True, exist_ok=True)

    # download existing full parquet
    bucket.blob(SALES_OBJECT).download_to_filename(RAW_DIR / "sales.parquet")

    # download incoming excels
    prefix = f"{INCOMING_PREFIX}/{BATCH_DATE}/"
    excel_blobs = [
        b for b in client.list_blobs(BUCKET, prefix=prefix)
        if b.name.lower().endswith(".xlsx")
    ]

    if not excel_blobs:
        print(f"No Excel files found under gs://{BUCKET}/{prefix}")
        return

    for blob in excel_blobs:
        blob.download_to_filename(NEW_SALES_DIR / Path(blob.name).name)

    # run your existing merge
    subprocess.run(["python", "-m", "src.sales_merging"], cwd=LOCAL_ROOT, check=True)

    # run your existing aggregation build
    subprocess.run(["python", "-m", "src.build_processed", "--force"], cwd=LOCAL_ROOT, check=True)

    # upload updated full parquet
    bucket.blob(SALES_OBJECT).upload_from_filename(RAW_DIR / "sales.parquet")

    # upload processed aggregation parquet files
    for file in PROCESSED_DIR.glob("*.parquet"):
        bucket.blob(f"{PROCESSED_PREFIX}/{file.name}").upload_from_filename(file)

    # archive processed excels
    for blob in excel_blobs:
        archive_name = blob.name.replace(INCOMING_PREFIX, ARCHIVE_PREFIX, 1)
        bucket.copy_blob(blob, bucket, archive_name)
        blob.delete()

    print("Sales merge + aggregation pipeline completed.")


if __name__ == "__main__":
    main()