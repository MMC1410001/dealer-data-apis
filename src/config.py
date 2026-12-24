from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

@dataclass(frozen=True)
class Paths:
    RAW_SALES_PARQUET: Path = Path("data/raw/sales.parquet")
    RAW_PRODUCTS_XLSX: Path = Path("data/raw/Product Master.xlsx")
    RAW_DEALERS_PARQUET: Path = Path("data/raw/all_dealers.parquet") 
    PROCESSED_DIR: Path = Path("data/processed")

@dataclass(frozen=True)
class Cols:
    # ---- SALES FACT (raw parquet) ----
    DEALER_ID: str = "dealer_code"                       # primary key: dealer id
    CHANNEL_ID: str = "distribution_channel_code"        # channel
    INVOICE_DATE: str = "invoice_date"                   # invoice date (string currently)

    # Value metric (configurable; MOM wants Sale Amount later)
    VALUE_COL: str = "gsr"                    # default; swap later to gsr if requested

    # Volume metric in litres
    # Pick the one that is actually "litres". Most likely `sale_volume` or `final_sales_vol`.
    VOLUME_COL: str = "final_sales_vol"                      # change to "uom" if that's the right one
    TRANSACTION_TYPE: str = "billing_type"

    # Product key in sales (to map to product master)
    # Choose the most reliable SKU id in sales: sku_no is often numeric string, sku is name-ish.
    SKU_KEY_IN_SALES: str = "sku_no"                     # join key to products.skucode

    # ---- DEALER DIM (all_dealers.parquet) ----
    DEALER_DIM_ID: str = "Customer"                      # numeric id in dealer master; BUT sales uses dealer_code string.

    # ---- PRODUCT DIM (Product Master.xlsx) ----
    SKU_KEY_IN_PRODUCTS: str = "skucode"
    BASEPRODUCT_ID: str = "baseproduct"
    BASEPRODUCT_NAME: str = "baseProductName"
    CATEGORY_CODE: str = "categoryCode"
    CATEGORY_NAME: str = "categoryName"
    SUBCATEGORY_CODE: str = "subCategoryCode"
    SUBCATEGORY_NAME: str = "p_subcategoryname"
    SUBBRAND_CODE: str = "subBrandCode"
    SUBBRAND_NAME: str = "subBrandName"
    

CHANNEL_MAP = {
    "12": "Institutional",
    "21": "Franchise",
    "11": "Trade",
    12: "Institutional",
    21: "Franchise",
    11: "Trade",
}

# FY_START_MONTH = 4  # Apr
# FY_START_DAY = 1
