"""Local pressure: orders still looking for a rider, divided by free rider slots close by."""

import math
import time
from dataclasses import asdict, dataclass

from app.config import get_settings
from app.db import Conn
from app.geo import store

RADIUS_M = 3000
MIN_WAITING = 5  # one unlucky order is not a surge
_CACHE_S = 1.0
_cache: dict[tuple[float, float], tuple[float, "Surge"]] = {}


@dataclass(frozen=True)
class Surge:
    waiting_orders: int
    free_slots: int
    ratio: float
    active: bool

    def json(self) -> dict:
        return asdict(self)


async def measure(conn: Conn, lat: float, lng: float) -> Surge:
    key = (round(lat, 2), round(lng, 2))
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < _CACHE_S:
        return hit[1]
    d_lat = RADIUS_M / 111_320
    d_lng = d_lat / math.cos(math.radians(lat))
    waiting = await conn.fetchval(
        """SELECT count(*) FROM orders o WHERE status = 'READY' AND rider_id IS NULL
             AND pickup_lat BETWEEN $1 AND $2 AND pickup_lng BETWEEN $3 AND $4
             AND NOT EXISTS (SELECT 1 FROM offers f WHERE f.order_id = o.id AND f.status = 'PENDING')""",
        lat - d_lat,
        lat + d_lat,
        lng - d_lng,
        lng + d_lng,
    )
    online = [n.rider_id for n in await store.nearby(lat, lng, RADIUS_M)]
    free = await conn.fetchval(
        "SELECT coalesce(sum(capacity - load), 0)::int FROM riders WHERE id = ANY($1::text[])", online
    )
    ratio = round(waiting / max(1, free), 2)
    result = Surge(waiting, free, ratio, waiting >= MIN_WAITING and ratio >= get_settings().surge_threshold)
    if len(_cache) > 1000:
        _cache.clear()
    _cache[key] = (time.monotonic(), result)
    return result
