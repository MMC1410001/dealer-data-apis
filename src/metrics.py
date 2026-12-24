from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram, make_asgi_app
from fastapi import FastAPI

REDIS_HITS = Counter("redis_cache_hits_total", "Redis cache hits")
REDIS_MISSES = Counter("redis_cache_misses_total", "Redis cache misses")
REDIS_ERRORS = Counter("redis_cache_errors_total", "Redis errors (fallback triggered)")
DS_DURATION = Histogram(
    "data_service_request_duration_seconds",
    "Data service request latency",
    buckets=[0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0],
)
REFRESH_LAG = Gauge("refresh_lag_seconds", "Seconds since last data refresh")


def instrument_app(app: FastAPI) -> None:
    """Mount /metrics endpoint on a FastAPI app."""
    app.mount("/metrics", make_asgi_app())
