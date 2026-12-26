from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends

from app.db import pool
from app.dispatch import offers
from app.errors import ApiError
from app.geo import store
from app.ratelimit import per_user
from app.schemas import Point
from app.security import CurrentUser, Principal, ensure_self_or_admin, require

router = APIRouter(prefix="/api/riders/{rider_id}", tags=["riders"])


def own_rider(rider_id: str, user: Annotated[Principal, Depends(require("rider"))]) -> Principal:
    if user.id != rider_id:
        raise ApiError(403, "FORBIDDEN", "You can only act as yourself.")
    return user


OwnRider = Annotated[Principal, Depends(own_rider)]


@router.post("/location", dependencies=[per_user("ping", 60, 300)])
async def ping(rider_id: str, body: Point, user: OwnRider) -> dict:
    """Send every 5 seconds. After 60 seconds of silence the rider is offline and gets no offers."""
    at = await store.ping(rider_id, body.lat, body.lng)
    return {"ok": True, "online": True, "at": datetime.fromtimestamp(at, UTC)}


@router.get("")
async def rider_state(rider_id: str, user: CurrentUser) -> dict:
    ensure_self_or_admin(user, rider_id)
    row = await pool().fetchrow("SELECT id, capacity, load FROM riders WHERE id = $1", rider_id)
    if row is None:
        raise ApiError(404, "RIDER_NOT_FOUND", "There is no rider with this id.")
    where = await store.position(rider_id)
    return {
        **dict(row),
        "online": bool(where and where.online),
        "location": {"lat": where.lat, "lng": where.lng} if where else None,
        "last_seen_at": datetime.fromtimestamp(where.at, UTC) if where else None,
    }


@router.get("/offers")
async def list_offers(rider_id: str, user: CurrentUser) -> dict:
    """Offers this rider can accept right now."""
    ensure_self_or_admin(user, rider_id)
    rows = await pool().fetch(
        """SELECT f.id AS offer_id, f.order_id, f.expires_at, f.distance_m, f.reason, o.restaurant_id,
                  jsonb_build_object('lat', o.pickup_lat, 'lng', o.pickup_lng) AS pickup,
                  jsonb_build_object('lat', o.drop_lat, 'lng', o.drop_lng) AS dropoff
           FROM offers f JOIN orders o ON o.id = f.order_id
           WHERE f.rider_id = $1 AND f.status = 'PENDING' AND f.expires_at > now() ORDER BY f.created_at""",
        rider_id,
    )
    return {"offers": [dict(r) for r in rows]}


def _answer(offer, status: str) -> dict:
    return {"offer_id": offer["id"], "order_id": offer["order_id"], "rider_id": offer["rider_id"], "status": status}


@router.post("/offers/{offer_id}/accept")
async def accept(rider_id: str, offer_id: str, user: OwnRider) -> dict:
    """409 OFFER_EXPIRED after 30 seconds. Accepting twice is safe."""
    return _answer(await offers.accept(user, rider_id, offer_id), "ACCEPTED")


@router.post("/offers/{offer_id}/decline")
async def decline(rider_id: str, offer_id: str, user: OwnRider) -> dict:
    """Passes the order to the next rider at once."""
    return _answer(await offers.decline(user, rider_id, offer_id), "DECLINED")
