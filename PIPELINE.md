# Dealer APIs — Data Pipeline

## Architecture Overview

```
ZSD Excel (from SAP)
       │
       ▼  scripts/ingest_zsd.py
data/raw/sales.parquet          ← all raw sales, append-only
       │
       ▼  python -m src.build_processed --force
data/processed/
  dealer_day_baseproduct.parquet
  dealer_day_category.parquet
  dealer_day_channel.parquet
  dealer_day_subbrand.parquet   ← pre-aggregated by (dealer, date, dimension)
       │
       ▼  scripts/sync_to_postgres.py
PostgreSQL
  dealer_day_baseproduct        ← same rows, lives in remote DB
  dealer_day_category
  dealer_day_channel
  dealer_day_subbrand
       │
       ▼  FastAPI (src/api.py)
Redis (response cache, 26h TTL) ← checked on every request
       │ miss only
       ▼
Postgres query → cache result → return JSON
```

---

## Daily Update (3 steps)

### Step 1 — Ingest new ZSD file

```bash
python scripts/ingest_zsd.py path/to/ZSD_20250702.xlsx
```

- Reads the new ZSD Excel (`.xlsx`, `.xls`, or `.csv`)
- Finds `MAX(invoice_date)` in `data/raw/sales.parquet`
- Appends only rows where `invoice_date > current max`
- Safe to run twice — second run inserts nothing
- Writes atomically (temp file + rename), so a crash never corrupts the parquet

### Step 2 — Rebuild aggregations

```bash
python -m src.build_processed --force
```

- Reads full `data/raw/sales.parquet` (all history)
- Joins with `data/raw/Product Master.xlsx` to attach product/category/subbrand names
- Writes 4 aggregated parquet files to `data/processed/`
- Runs entirely in-memory via DuckDB — typically fast (minutes)

### Step 3 — Sync new rows to Postgres

```bash
python scripts/sync_to_postgres.py
```

- Reads `MAX(invoice_date)` from Postgres
- Inserts only rows from the 4 parquets where `invoice_date > that max`
- **Never deletes** — data is append-only, old rows are never wrong
- Bumps the Redis cache version key → all cached API responses immediately become stale and are replaced on next request

---

## How Redis and Postgres Work Together

**On every API request:**

1. Check Redis for a cached response (key = endpoint + dealer_id + params + cache version)
2. **Cache hit** → return JSON immediately, Postgres never touched
3. **Cache miss** → run SQL against Postgres, store result in Redis (TTL 26h), return JSON

At steady state the vast majority of requests hit Redis. Postgres is only queried on the first request for each unique (dealer, params) combination after a sync or cache expiry.

**After a sync**, `sync_to_postgres.py` bumps a `cache_version` key in Redis. Since all cache keys include this version, every existing cached response becomes a miss on the next request and gets refreshed from Postgres. No explicit deletion needed.

If Redis is unreachable, the API falls back to querying Postgres directly on every request (circuit breaker opens after 5 failures, retries after 30s).

---

## Data Model

The 4 Postgres tables are pre-aggregations of raw sales, one row per unique combination of (dealer + date + dimension). They are **not** raw invoice lines.

| Table | Grain | Rows (approx) |
|-------|-------|---------------|
| `dealer_day_baseproduct` | dealer × date × channel × baseproduct | 12M |
| `dealer_day_category` | dealer × date × channel × category × subcategory | 7.7M |
| `dealer_day_channel` | dealer × date × channel | 3M |
| `dealer_day_subbrand` | dealer × date × channel × subbrand | 5.8M |

MTD / YTD / custom date ranges are applied at **query time** by the API as `WHERE invoice_date BETWEEN x AND y`. The tables themselves store all historical dates.

---

## One-time Operations

### First-time migration (already done)

```bash
# Connect VPN first
python scripts/migrate_parquet_to_pg.py
```

Loads all 4 parquet files into Postgres from scratch. Only needed once. Took ~2.5h over VPN for the initial 28.5M rows.

### Force full reload (if Postgres gets corrupted / out of sync)

```bash
python scripts/sync_to_postgres.py --full-replace
```

TRUNCATEs all 4 tables and reloads everything from the current parquets. Takes as long as the original migration.

---

## File Layout

```
dealer_apis/
├── data/
│   ├── raw/
│   │   ├── sales.parquet          # all raw sales (grows with each ingest)
│   │   └── Product Master.xlsx    # product dimension (update manually when products change)
│   └── processed/
│       ├── dealer_day_baseproduct.parquet
│       ├── dealer_day_category.parquet
│       ├── dealer_day_channel.parquet
│       └── dealer_day_subbrand.parquet
├── scripts/
│   ├── ingest_zsd.py              # Step 1: append ZSD to sales.parquet
│   ├── sync_to_postgres.py        # Step 3: push new rows to Postgres
│   └── migrate_parquet_to_pg.py   # one-time initial migration
├── src/
│   ├── api.py                     # FastAPI app
│   ├── build_processed.py         # Step 2: rebuild aggregated parquets
│   ├── cache.py                   # Redis cache-aside + circuit breaker
│   ├── db.py                      # asyncpg connection pool
│   └── config.py                  # paths + column name config
└── .env                           # PG_HOST, PG_PORT, PG_DB, PG_USER, PG_PASSWORD,
                                   # REDIS_HOST, REDIS_PORT, DEALER_API_KEY
```

---

## Environment Variables

| Variable | Description | Example |
|----------|-------------|---------|
| `PG_HOST` | Postgres host | `203.0.113.10` |
| `PG_PORT` | Postgres port | `5434` |
| `PG_DB` | Database name | `dealer_api` |
| `PG_USER` | Database user | `dealer_user` |
| `PG_PASSWORD` | Database password | *(set at runtime)* |
| `REDIS_HOST` | Redis hostname | `dev-dealer-api-redis` |
| `REDIS_PORT` | Redis port | `6379` |
| `REDIS_CACHE_TTL_SECONDS` | Cache TTL | `93600` (26h) |
| `DEALER_API_KEY` | API auth key | *(set at runtime)* |
