"""Cart-recs settings, all from CART_RECS_* env vars (no hard-coded hosts or passwords)."""
from __future__ import annotations

import os

from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv("CART_RECS_DATABASE_URL", "")          # postgresql://cart_recs_user:...@host:port/db
REDIS_URL = os.getenv("CART_RECS_REDIS_URL", "")                # redis://host:port/0 ; empty = no caching
CACHE_TTL_SECONDS = int(os.getenv("CART_RECS_CACHE_TTL_SECONDS", "93600"))   # 26 h
POOL_MAX = int(os.getenv("CART_RECS_POOL_MAX", "2"))   # x workers; sales pool is 20/worker
SCHEMA = "cart_recs"
