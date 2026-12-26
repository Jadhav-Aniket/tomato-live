"""Token bucket in Redis, shared by every web process. Refill and spend happen in one atomic script."""

import logging
import math
from typing import Annotated

from fastapi import Depends, Request
from redis.exceptions import RedisError

from app.cache import redis
from app.errors import ApiError
from app.security import CurrentUser

log = logging.getLogger("tomato.ratelimit")

_BUCKET = """
local burst, rate = tonumber(ARGV[1]), tonumber(ARGV[2])
local t = redis.call('TIME')
local now = t[1] + t[2] / 1000000
local saved = redis.call('HMGET', KEYS[1], 'tokens', 'at')
local tokens = math.min(burst, (tonumber(saved[1]) or burst) + math.max(0, now - (tonumber(saved[2]) or now)) * rate)
local allowed = tokens >= 1
if allowed then tokens = tokens - 1 end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'at', tostring(now))
redis.call('EXPIRE', KEYS[1], math.ceil(burst / rate) + 1)
return {allowed and 1 or 0, tostring(allowed and 0 or (1 - tokens) / rate)}
"""


async def spend(name: str, who: str, burst: int, per_minute: float) -> None:
    try:
        allowed, wait = await redis().eval(_BUCKET, 1, f"rl:{name}:{who}", burst, per_minute / 60)
    except RedisError:
        # Failing open: losing the limiter must not take ordering down with it.
        log.warning("rate limiter unavailable, allowing request")
        return
    if not int(allowed):
        retry = max(1, math.ceil(float(wait)))
        raise ApiError(
            429,
            "RATE_LIMITED",
            f"Too many requests. Try again in {retry} s.",
            {"limit": name, "retry_after_seconds": retry},
            {"Retry-After": str(retry)},
        )


def client_ip(request: Request) -> str:
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")


def per_user(name: str, burst: int, per_minute: float):
    async def check(user: CurrentUser) -> None:
        await spend(name, user.id, burst, per_minute)

    return Depends(check)


def per_ip(name: str, burst: int, per_minute: float):
    async def check(ip: Annotated[str, Depends(client_ip)]) -> None:
        await spend(name, ip, burst, per_minute)

    return Depends(check)
