# Production deployment

This service is **FastAPI + DuckDB over static Parquet** (OLAP-style reads). Thread-heavy sync routes need a **large AnyIO thread pool** per worker and **multiple workers** so ~**150 concurrent** in-flight requests do not pile up behind Starlette’s default **40** threads.

## Production testing: ~150 concurrent users (QA / k6 parity)

Use this as the bar before promoting a build to **dev/stage/prod**:

1. **Container / process:** Use the **Dockerfile** command (`gunicorn` + `UvicornWorker`, `WEB_CONCURRENCY` ≥ 2 on non-trivial CPU). Do not run a **single** Uvicorn worker for this load class without verifying thread pool sizing.
2. **Env (match what you ship):** Set `DEALER_API_KEY`, `API_THREADPOOL_SIZE` (default **256** in image), `DUCKDB_THREADS` (image default **2**; app allows up to 16), and **`API_CACHE_TTL_SECONDS`** (e.g. **180** for normal prod-like caching). For “always compute” stress only, TTL **0**.
3. **Edge:** Load balancer / ingress **read timeout ≥ 120s** (align with `GUNICORN_TIMEOUT` and k6 `HTTP_TIMEOUT` in `tests/k6_dealer_config.js`).
4. **Gate:** Run `scripts/predeploy-loadtest.ps1` against a local build, or point k6 at the deployed base URL (`tests/k6_predeploy_gate.js`, `VUS=150`, sequential scenarios).

**“Prod ready”** here means: correct process model + env + timeouts, **and** your chosen gate (k6 or equivalent) passes on **representative data** and **target hardware**. It is not a guarantee under arbitrary traffic mixes or much larger concurrency; see *Higher scale* below.

## Clarify the target with product (higher scale)

- **10k concurrent TCP connections** (e.g. mobile apps with long-lived sessions) ≠ **10k requests/second**.  
  Capacity is usually expressed as **sustained RPS**, **p95 latency**, and **acceptable error rate**.
- These APIs run **CPU-heavy aggregations** per request. Expect **dozens–low hundreds of RPS per vCPU** depending on Parquet size and query shape, unless you add **caching** (in-app TTL + optional CDN/edge).

## What to tell DevOps

### 1. Process model

- Run **multiple worker processes** (not a single `uvicorn` worker).
- **Recommended:** `gunicorn` + `uvicorn.workers.UvicornWorker`  
  - Workers ≈ **(2 × CPU cores) + 1** per pod/VM (tune after load test).
- Example:
  ```bash
  gunicorn src.api:app -k uvicorn.workers.UvicornWorker -w 4 -b 0.0.0.0:8000 --timeout 120
  ```
- **Why:** Each worker is a separate process; DuckDB is used via **thread-local connections** inside each worker. More workers = more parallel request handling (until disk/CPU saturates).

#### Windows (local dev)

**Gunicorn does not run on Windows** (`fcntl` is Unix-only). Use Uvicorn’s built-in workers instead:

```powershell
cd C:\path\to\dealer_apis
$env:API_THREADPOOL_SIZE=256
python -m uvicorn src.api:app --host 0.0.0.0 --port 8000 --workers 4 --timeout-keep-alive 300
```

For **~150 simultaneous users**, set `API_THREADPOOL_SIZE` high enough per process (default `256` in code/Docker). With `--workers 4`, total throughput is bounded by CPU and disk, not the old **40-thread** AnyIO cap per worker.

Production on **Linux** (Docker, Kubernetes, most cloud VMs) should still use **gunicorn** as above.

### 2. Horizontal scaling

- Deploy **multiple replicas** behind a load balancer (ALB / NGINX / K8s Ingress).
- **Sticky sessions not required** (stateless API; data on shared disk or image).
- **Autoscale on:** CPU, memory, and **request latency** (if available).

### 3. Data layer (critical)

- Parquet files must be on **fast local SSD** (or memory-backed volume). **NFS for heavy Parquet scanning often hurts latency**; prefer local copy per node or fast object storage with aggressive caching.
- On **every deploy** that refreshes data: roll pods so all replicas see the same dataset version (or use a versioned path + symlink swap).

### 4. Environment variables

| Variable | Purpose |
|----------|---------|
| `DEALER_API_KEY` | **Required in prod.** Shared secret; empty disables auth (dev only). |
| `ALLOWED_ORIGINS` | Comma-separated CORS origins; tighten for prod. |
| `WEB_CONCURRENCY` | **Gunicorn `-w`**. Dockerfile default `4`; tune to **~(2 × vCPU) + 1** per instance and re-test. |
| `DUCKDB_THREADS` | Threads **per DuckDB query** (Dockerfile `2`; app default if unset `4`, capped at 16). Keep **low** (1–4) under high concurrency so many queries don’t oversubscribe CPU. |
| `API_THREADPOOL_SIZE` | Max **concurrent sync route handlers per worker** (default `256` in Docker/code). Starlette/AnyIO’s default is **40**; raise for ~150 parallel users; lower if workers OOM. |
| `API_CACHE_TTL_SECONDS` | In-process response cache TTL in seconds (app default **180**; **0** disables). Align with data freshness; improves steady-state latency under load. |
| `GUNICORN_TIMEOUT` | Worker silent timeout in seconds (Dockerfile default `300`). Align load-tool and reverse-proxy timeouts to be **≥** this. |

### 5. Reverse proxy / edge

- **TLS** termination at proxy.
- **Timeouts:** upstream read timeout **≥ 120–300s** when testing **100+ concurrent** users (queueing + slow reports). Match JMeter/k6/Playwright HTTP timeouts to the same range so failures reflect server capacity, not a short client deadline.
- **If latency percentiles cluster near one value (e.g. ~20s):** check for an **edge upstream read timeout** near that value. Set **ingress/proxy timeouts ≥ `GUNICORN_TIMEOUT`** (and use a k6 **`HTTP_TIMEOUT`** at least as large as the proxy) so failures are not premature client/proxy cuts while the app is still queued or computing.
- **HTTPS dev:** ensure **`ALLOWED_ORIGINS`** includes your real `https://…` front-end origin. k6 scripts under `tests/` use `tests/k6_dealer_config.js`: set **`BASE_URL`**, optional **`HTTP_TIMEOUT`** (default `120s`), and **`TLS_INSECURE=1`** only for self-signed certs (never production).
- **Rate limiting** at gateway (per API key / per IP) to protect against abuse and thundering herds.
- **Compression:** app enables **GZip** for large JSON; ensure proxy does not double-compress incorrectly (usually OK).

### 6. Caching

The app already uses an **in-process TTL cache** (`API_CACHE_TTL_SECONDS`, default **180**). That is what makes **~150 concurrent** users with repeated graph URLs behave like production steady state.

For **10k-class** usage also add:

- **HTTP cache:** `Cache-Control` + short TTL at CDN/proxy for identical GET URLs, **or**
- **Redis / shared cache** keyed by full URL or normalized query hash if you need **cross-replica** reuse (in-process cache is per pod).

Without **some** form of caching or pre-aggregation, **very large** simultaneous heavy fan-out will eventually overwhelm CPU/IO regardless of worker count.

### 7. Observability

- **Metrics:** RPS, p50/p95 latency, 4xx/5xx, worker restarts.
- **Logs:** structured JSON; **never log** `x-api-key`.
- **Health:** `GET /health` for liveness/readiness (includes dataset max date).

### 8. Security

- Do not expose `/docs` / `/redoc` on public internet in prod (restrict by network or disable).
- Rotate `DEALER_API_KEY`; prefer **per-client keys** or OAuth if moving beyond a single shared secret.

### 9. Long-term if load keeps growing

DuckDB-on-parquet in each API pod **does not scale linearly forever**. If sustained load exceeds what replicas + cache can handle:

- Pre-aggregate into **Postgres / ClickHouse / BigQuery** and serve from there, **or**
- Pre-compute **per-dealer JSON** into object storage and serve static blobs.

---

## Docker

Build and run (set a real key; optionally tune workers for vCPU):

```bash
docker build -t dealer-apis .
docker run -p 8000:8000 \
  -e DEALER_API_KEY="replace-me" \
  -e WEB_CONCURRENCY=4 \
  -e API_THREADPOOL_SIZE=256 \
  -e DUCKDB_THREADS=2 \
  -e API_CACHE_TTL_SECONDS=180 \
  -e GUNICORN_TIMEOUT=300 \
  dealer-apis
```

See `Dockerfile` for defaults (`gunicorn` + multiple `UvicornWorker` processes).
