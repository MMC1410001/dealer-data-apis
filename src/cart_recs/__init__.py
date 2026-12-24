from src.cart_recs.router import router as cart_recs_router
from src.cart_recs import cache as _cache, queries as _queries


async def close_cart_recs() -> None:
    """Close the cart-recs DB pool and Redis client (called from the app's shutdown)."""
    await _queries.close()
    await _cache.close()

__all__ = ["cart_recs_router", "close_cart_recs"]
