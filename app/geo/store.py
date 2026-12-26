"""Rider locations in Redis. A ping is one atomic script and never touches Postgres.

riders:geo          GEO index of online riders
riders:seen         sorted set, rider -> last ping (seconds); drives offline detection
riders:provisional  eval riders that have a starting point but have never pinged
rider:{id}          hash with lat, lng, at, kmh
"""

import json
from dataclasses import dataclass

from app.cache import redis
from app.config import get_settings
from app.events import rider_channel

GEO, SEEN, PROVISIONAL = "riders:geo", "riders:seen", "riders:provisional"

_PING = """
local id, lat, lng = ARGV[1], tonumber(ARGV[2]), tonumber(ARGV[3])
local t = redis.call('TIME')
local now = t[1] + t[2] / 1000000
local p = redis.call('HMGET', KEYS[4], 'lat', 'lng', 'at', 'kmh')
local kmh = tonumber(p[4])
if p[1] and redis.call('SISMEMBER', KEYS[3], id) == 0 then
  local dt = now - tonumber(p[3])
  if dt >= 1 and dt <= 60 then
    local dy = (lat - tonumber(p[1])) * 111320
    local dx = (lng - tonumber(p[2])) * 111320 * math.cos(math.rad(lat))
    local seen = math.sqrt(dx * dx + dy * dy) / dt * 3.6
    -- Above 90 km/h in a city it is a GPS jump, not a speed.
    if seen <= 90 then kmh = kmh and (0.7 * kmh + 0.3 * seen) or seen end
  end
end
redis.call('GEOADD', KEYS[1], lng, lat, id)
redis.call('ZADD', KEYS[2], now, id)
redis.call('SREM', KEYS[3], id)
redis.call('HSET', KEYS[4], 'lat', ARGV[2], 'lng', ARGV[3], 'at', string.format('%.3f', now))
if kmh then redis.call('HSET', KEYS[4], 'kmh', string.format('%.2f', kmh)) end
redis.call('EXPIRE', KEYS[4], 86400)
redis.call('PUBLISH', KEYS[5], cjson.encode({kind='location', lat=lat, lng=lng, at=now, kmh=kmh, online=true}))
return string.format('%.3f', now)
"""

_NEARBY = """
local t = redis.call('TIME')
local now = t[1] + t[2] / 1000000
local found = redis.call('GEOSEARCH', KEYS[1], 'FROMLONLAT', ARGV[1], ARGV[2], 'BYRADIUS', ARGV[3], 'm',
                         'ASC', 'COUNT', 1000, 'WITHDIST')
local out = {}
for _, r in ipairs(found) do
  local seen = redis.call('ZSCORE', KEYS[2], r[1])
  local age = seen and now - tonumber(seen)
  if age and age < tonumber(ARGV[4]) then
    out[#out + 1] = {r[1], r[2], redis.call('SISMEMBER', KEYS[3], r[1]), tostring(age)}
  end
end
return out
"""

# Check and remove in one step, so a ping that lands during the sweep is not lost.
_SWEEP = """
local t = redis.call('TIME')
local gone = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', t[1] + t[2] / 1000000 - tonumber(ARGV[1]), 'LIMIT', 0, 500)
for _, id in ipairs(gone) do
  redis.call('ZREM', KEYS[1], id)
  redis.call('ZREM', KEYS[2], id)
  redis.call('SREM', KEYS[3], id)
  redis.call('PUBLISH', ARGV[2] .. id, ARGV[3])
end
return gone
"""


@dataclass(frozen=True)
class Nearby:
    rider_id: str
    distance_m: float
    provisional: bool
    silent_s: float


@dataclass(frozen=True)
class RiderPosition:
    lat: float
    lng: float
    at: float
    kmh: float | None
    online: bool


async def ping(rider_id: str, lat: float, lng: float) -> float:
    return float(
        await redis().eval(
            _PING,
            5,
            GEO,
            SEEN,
            PROVISIONAL,
            f"rider:{rider_id}",
            rider_channel(rider_id),
            rider_id,
            repr(lat),
            repr(lng),
        )
    )


async def seed_provisional(riders: list[tuple[str, float, float]]) -> None:
    seconds, micros = await redis().time()
    now = seconds + micros / 1_000_000
    async with redis().pipeline(transaction=True) as pipe:
        for rider_id, lat, lng in riders:
            pipe.geoadd(GEO, (lng, lat, rider_id))
            pipe.zadd(SEEN, {rider_id: now})
            pipe.sadd(PROVISIONAL, rider_id)
            pipe.hset(f"rider:{rider_id}", mapping={"lat": repr(lat), "lng": repr(lng), "at": f"{now:.3f}"})
            pipe.expire(f"rider:{rider_id}", 86400)
        await pipe.execute()


async def nearby(lat: float, lng: float, radius_m: float) -> list[Nearby]:
    """Online riders, nearest first."""
    rows = await redis().eval(
        _NEARBY, 3, GEO, SEEN, PROVISIONAL, lng, lat, radius_m, get_settings().rider_offline_seconds
    )
    return [Nearby(rider_id, float(dist), bool(int(prov)), float(age)) for rider_id, dist, prov, age in rows]


async def position(rider_id: str) -> RiderPosition | None:
    return (await positions([rider_id]))[rider_id]


async def positions(rider_ids: list[str]) -> dict[str, RiderPosition | None]:
    async with redis().pipeline(transaction=False) as pipe:
        pipe.time()
        for rider_id in rider_ids:
            pipe.hgetall(f"rider:{rider_id}")
        (seconds, micros), *rows = await pipe.execute()
    now, limit = seconds + micros / 1_000_000, get_settings().rider_offline_seconds
    return {
        rider_id: RiderPosition(
            float(h["lat"]),
            float(h["lng"]),
            float(h["at"]),
            float(h["kmh"]) if "kmh" in h else None,
            now - float(h["at"]) < limit,
        )
        if h
        else None
        for rider_id, h in zip(rider_ids, rows, strict=True)
    }


async def sweep_offline() -> list[str]:
    return await redis().eval(
        _SWEEP,
        3,
        GEO,
        SEEN,
        PROVISIONAL,
        get_settings().rider_offline_seconds,
        rider_channel(""),
        json.dumps({"kind": "offline"}),
    )
