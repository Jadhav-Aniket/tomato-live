from redis.asyncio import Redis

from app.config import get_settings

_redis: Redis | None = None


def redis() -> Redis:
    """Process-wide client. Redis only holds data that rider pings rebuild within seconds."""
    global _redis
    if _redis is None:
        _redis = Redis.from_url(get_settings().redis_url, decode_responses=True, health_check_interval=30)
    return _redis


async def close() -> None:
    global _redis
    if _redis is not None:
        await _redis.aclose()
        _redis = None
