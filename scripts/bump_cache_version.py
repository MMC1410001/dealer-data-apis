"""
Run this at the END of the 9am data refresh job, after Postgres tables are loaded.
Sets dealer_api:cache_version in Redis so all app servers pick up the new version prefix.
Old Redis keys become unreachable and expire naturally via their 26h TTL.

Usage:
    python scripts/bump_cache_version.py
    python scripts/bump_cache_version.py --version 20260703
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv
load_dotenv(ROOT / ".env")

import redis.asyncio as aioredis
from datetime import date


async def bump(version: str) -> None:
    host = os.getenv("REDIS_HOST", "dev-dealer-api-redis")
    port = int(os.getenv("REDIS_PORT", "6379"))
    r = aioredis.Redis(host=host, port=port, db=0, decode_responses=True)
    try:
        await r.set("dealer_api:cache_version", version)
        print(f"Cache version set to: {version}")
    finally:
        await r.aclose()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", default=date.today().strftime("%Y%m%d"))
    args = parser.parse_args()
    asyncio.run(bump(args.version))


if __name__ == "__main__":
    main()
