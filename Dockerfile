FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# API source only — data lives in Postgres, not on disk
COPY src/ ./src/

ENV HOME=/tmp
ENV TZ="Asia/Kolkata"

# ── Postgres connection (override at runtime — never bake credentials here) ──
ENV PG_HOST=""
ENV PG_PORT="5434"
ENV PG_DB="dealer_api"
ENV PG_USER="dealer_user"
ENV PG_PASSWORD=""

# ── Redis ────────────────────────────────────────────────────────────────────
ENV REDIS_HOST="dev-dealer-api-redis"
ENV REDIS_PORT="6379"
ENV REDIS_CACHE_TTL_SECONDS="93600"

# ── API ──────────────────────────────────────────────────────────────────────
ENV DEALER_API_KEY=""
ENV ALLOWED_ORIGINS=""
ENV API_BROWSER_CACHE_SECONDS="120"

# ── Gunicorn ─────────────────────────────────────────────────────────────────
# WEB_CONCURRENCY: number of async workers. Each holds an asyncpg connection
# pool to Postgres. 4 is a safe default; increase if CPU-bound.
ENV WEB_CONCURRENCY="4"
ENV GUNICORN_TIMEOUT="120"

EXPOSE 8000

CMD ["sh", "-c", "exec gunicorn src.api:app \
  -k uvicorn.workers.UvicornWorker \
  -w ${WEB_CONCURRENCY} \
  -b 0.0.0.0:8000 \
  --timeout ${GUNICORN_TIMEOUT} \
  --graceful-timeout 30 \
  --access-logfile - \
  --error-logfile - \
  --access-logformat '%(h)s %(t)s \"%(r)s\" %(s)s %(b)sB %(L)ss'"]
