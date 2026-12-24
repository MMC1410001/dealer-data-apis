"""Load one cart-recs build into schema cart_recs, then bump cartrec:version.

python -m src.cart_recs.load <load_dir>
<load_dir> holds dealer.tsv, dealer_rec.tsv, dealer_scheme.tsv, scheme.tsv, catalog_sku.tsv, model.json, meta.json
(written by the build repo's scripts/cart_recs_refresh.py).

Each table is COPYed into <table>_staging, indexed, then all are swapped in one transaction
(live -> <table>_old, staging -> live), so readers never see a half load. Only cart_recs is touched.
Redis: SET cartrec:version, then SCAN + DEL the previous version's cartrec:v{old}:* keys. Not part of
run_daily_pipeline.ps1; run it on its own, off-peak.
"""
from __future__ import annotations

import json
import os
import sys
import time

import psycopg2
import redis

from src.cart_recs import config
from src.cart_recs.cache import PREFIX, VERSION_KEY

S = config.SCHEMA
TABLES = {
    "dealer": ("dealer_code text NOT NULL, channel_group text NOT NULL, territory text",
               ["PRIMARY KEY (dealer_code, channel_group)"]),
    "dealer_rec": ("dealer_code text NOT NULL, channel_group text NOT NULL, section text NOT NULL, rank int NOT NULL, "
                   "product_code text NOT NULL, sku text, name text, unit_price float8, vol_per_unit float8, q float8, "
                   "days_90 int, territory_pen float8, base_score float8, scheme_ids int[], variants jsonb, why jsonb, "
                   "blend_model text, reason text, due boolean, days_since int, cycle_days float8",
                   ["PRIMARY KEY (dealer_code, channel_group, section, rank)"]),
    "dealer_scheme": ("dealer_code text NOT NULL, scheme_id int NOT NULL, days_left int, basis_now float8, gsr_now float8, "
                      "rs_per_unit float8, typical_month float8, shortfall float8, benefit_gain float8, reach float8, "
                      "eb_required_level int, eb_locked_pct float8",
                      ["PRIMARY KEY (dealer_code, scheme_id)"]),
    "scheme": ("scheme_id int NOT NULL, component text, label text, type text, basis text, cal_type text, "
               "per_qty float8, slabs jsonb",
               ["PRIMARY KEY (scheme_id)"]),
    "catalog_sku": ("sku text NOT NULL, product_code text NOT NULL, product_name text, shade_code text, shade_name text, "
                    "pack text, price float8, vol_per_unit float8, dealers int, colour_code text, dealers_c12 int",
                    ["PRIMARY KEY (sku)", "INDEX (product_code)"]),
}
MODEL_DDL = (f"CREATE TABLE IF NOT EXISTS {S}.model (version int PRIMARY KEY, as_of text, build_date text, "
             f"loaded_at timestamptz NOT NULL DEFAULT now(), rows jsonb, params jsonb)")
LOG_DDL = (f"CREATE TABLE IF NOT EXISTS {S}.load_log (id serial PRIMARY KEY, version int, started_at timestamptz, "
           "finished_at timestamptz, status text, rows jsonb, message text)")


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def build_staging(cur, t: str, cols: str, idx: list, path: str, version: int) -> int:
    st = f"{t}_staging"
    cur.execute(f"DROP TABLE IF EXISTS {S}.{st}")
    cur.execute(f"CREATE TABLE {S}.{st} ({cols})")
    with open(path, encoding="utf-8") as f:
        cur.copy_expert(f"COPY {S}.{st} FROM STDIN WITH (FORMAT text)", f, size=1 << 20)
    for i, spec in enumerate(idx):
        name = f"{t}_{'pk' if spec.startswith('PRIMARY') else 'ix' + str(i)}_v{version}"
        if spec.startswith("PRIMARY"):
            cur.execute(f"ALTER TABLE {S}.{st} ADD CONSTRAINT {name} {spec}")
        else:
            cur.execute(f"CREATE INDEX {name} ON {S}.{st} {spec[len('INDEX '):]}")
    cur.execute(f"ANALYZE {S}.{st}")
    cur.execute(f"SELECT count(*) FROM {S}.{st}")
    return cur.fetchone()[0]


def bump_redis(version: int) -> dict:
    if not config.REDIS_URL:
        log("CART_RECS_REDIS_URL not set: skipping cache bump")
        return {}
    r = redis.Redis.from_url(config.REDIS_URL, decode_responses=True)
    before = r.info("memory").get("used_memory_human")
    old = r.get(VERSION_KEY)
    r.set(VERSION_KEY, str(version), ex=config.CACHE_TTL_SECONDS)
    deleted = 0
    for v in {old, str(version)} - {None}:  # old version's keys, and any stale keys under the new number
        batch = []
        for k in r.scan_iter(match=f"{PREFIX}v{v}:*", count=1000):
            batch.append(k)
            if len(batch) >= 500:
                deleted += r.delete(*batch); batch = []
        if batch:
            deleted += r.delete(*batch)
    after = r.info("memory").get("used_memory_human")
    out = {"old_version": old, "new_version": version, "keys_deleted": deleted, "used_memory_before": before,
           "used_memory_after": after}
    log(f"redis: {out}")
    return out


def main(load_dir: str) -> None:
    if not config.DATABASE_URL:
        sys.exit("CART_RECS_DATABASE_URL is not set")
    meta = json.load(open(os.path.join(load_dir, "meta.json")))
    params = json.load(open(os.path.join(load_dir, "model.json")))
    conn = psycopg2.connect(config.DATABASE_URL)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("SELECT current_user")
    log(f"connected as {cur.fetchone()[0]}")
    cur.execute(MODEL_DDL)
    cur.execute(LOG_DDL)
    cur.execute(f"SELECT coalesce(max(version), 0) + 1 FROM {S}.model")
    version = cur.fetchone()[0]
    cur.execute(f"INSERT INTO {S}.load_log (version, started_at, status) VALUES (%s, now(), 'running') RETURNING id",
                (version,))
    log_id = cur.fetchone()[0]
    try:
        rows = {}
        for t, (cols, idx) in TABLES.items():
            t0 = time.time()
            rows[t] = build_staging(cur, t, cols, idx, os.path.join(load_dir, f"{t}.tsv"), version)
            log(f"{t}: {rows[t]:,} rows staged in {time.time() - t0:.0f}s")
            if rows[t] != meta["rows"].get(t, rows[t]):
                raise RuntimeError(f"{t}: staged {rows[t]} rows, files say {meta['rows'][t]}")
        if rows["dealer"] == 0 or rows["dealer_rec"] == 0:
            raise RuntimeError("empty build: refusing to swap")
        conn.autocommit = False
        cur.execute("SET LOCAL lock_timeout = '10s'")
        for t in TABLES:
            cur.execute(f"DROP TABLE IF EXISTS {S}.{t}_old")
            cur.execute(f"ALTER TABLE IF EXISTS {S}.{t} RENAME TO {t}_old")
            cur.execute(f"ALTER TABLE {S}.{t}_staging RENAME TO {t}")
        cur.execute(f"INSERT INTO {S}.model (version, as_of, build_date, rows, params) VALUES (%s, %s, %s, %s, %s)",
                    (version, meta.get("as_of"), meta.get("build_date"), json.dumps(rows), json.dumps(params)))
        conn.commit()
        conn.autocommit = True
        log(f"swapped in version {version}")
        for t in TABLES:
            cur.execute(f"DROP TABLE IF EXISTS {S}.{t}_old")
        cur.execute(f"DELETE FROM {S}.model WHERE version < %s - 7", (version,))  # keep a week of history
        try:   # the new version is already live; a cache failure must not mark the load failed
            rd = bump_redis(version)
        except Exception as e:  # noqa: BLE001
            log(f"WARNING: Redis bump failed ({e}); data is live, the API keys its cache by the DB version")
            rd = {"error": str(e)[:300]}
        cur.execute(f"SELECT pg_size_pretty(sum(pg_total_relation_size(c.oid))) FROM pg_class c "
                    f"JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s AND c.relkind = 'r'", (S,))
        size = cur.fetchone()[0]
        log(f"schema {S} size: {size}")
        cur.execute(f"UPDATE {S}.load_log SET finished_at = now(), status = 'ok', rows = %s, message = %s WHERE id = %s",
                    (json.dumps(rows), json.dumps({"size": size, "redis": rd}), log_id))
    except Exception as e:
        conn.rollback()
        conn.autocommit = True
        cur.execute(f"UPDATE {S}.load_log SET finished_at = now(), status = 'failed', message = %s WHERE id = %s",
                    (str(e)[:2000], log_id))
        log(f"FAILED: {e}")
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
