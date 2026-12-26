from collections import Counter
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.config import get_settings
from app.db import pool
from app.dispatch import surge
from app.geo import store
from app.ops import delays
from app.orders import view
from app.security import require

router = APIRouter(prefix="/api/ops", tags=["ops"], dependencies=[Depends(require("admin"))])


@router.get("/delays")
async def delay_reasons(limit: Annotated[int, Query(ge=1, le=500)] = 200) -> dict:
    """Live orders with a delay reason and the facts behind it, plus totals per reason."""
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT id FROM orders WHERE status NOT IN ('DELIVERED', 'CANCELLED')
                                   ORDER BY placed_at LIMIT $1""",
            limit,
        )
        found = await view.load_many(conn, [r["id"] for r in rows])
    items = [{"order_id": v.row["id"], "status": v.status, **delays.classify(v).json()} for v in found]
    return {
        "orders": len(items),
        "by_reason": Counter(i["reason"] for i in items),
        "delayed": [i for i in items if i["reason"] != "ON_TIME"],
    }


@router.get("/surge")
async def surge_map() -> dict:
    """Areas (about 1 km) with orders waiting for a rider, busiest first."""
    async with pool().acquire() as conn:
        areas = await conn.fetch(
            """SELECT avg(pickup_lat) AS lat, avg(pickup_lng) AS lng FROM orders WHERE status = 'READY' AND rider_id IS NULL
               GROUP BY round(pickup_lat::numeric, 2), round(pickup_lng::numeric, 2) ORDER BY count(*) DESC LIMIT 100"""
        )
        cells = [
            {"lat": a["lat"], "lng": a["lng"], **(await surge.measure(conn, a["lat"], a["lng"])).json()} for a in areas
        ]
    return {"threshold": get_settings().surge_threshold, "areas": sorted(cells, key=lambda c: -c["ratio"])}


@router.get("/riders/nearby")
async def nearby(
    lat: Annotated[float, Query(ge=-85, le=85)],
    lng: Annotated[float, Query(ge=-180, le=180)],
    radius_m: Annotated[int, Query(ge=1, le=50_000)] = 3000,
) -> dict:
    found = await store.nearby(lat, lng, radius_m)
    return {"riders": [{"rider_id": n.rider_id, "distance_m": round(n.distance_m)} for n in found]}
