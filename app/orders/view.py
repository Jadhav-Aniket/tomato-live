"""One read model for an order, shared by the order API, tracking, support and ops."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.db import Conn, Json, Record
from app.geo import store
from app.geo.eta import HANDOVER_S, route_s
from app.geo.store import RiderPosition

DISPATCH_ALLOWANCE_S = 60  # typical wait for a rider, used until one is assigned
APPROACH_ALLOWANCE_S = 300

_SQL = """
SELECT o.*, now() AS db_now, u.name AS restaurant_name, r.prep_minutes, ru.name AS rider_name,
  (SELECT count(*) FROM offers f WHERE f.order_id = o.id AND f.status = 'EXPIRED') AS offers_expired,
  (SELECT count(*) FROM offers f WHERE f.order_id = o.id AND f.status = 'DECLINED') AS offers_declined,
  (SELECT count(*) FROM offers f WHERE f.order_id = o.id AND f.status = 'PENDING') AS offers_pending,
  coalesce((SELECT jsonb_agg(jsonb_build_array(x.drop_lat, x.drop_lng) ORDER BY x.assigned_at)
     FROM orders x WHERE x.rider_id = o.rider_id AND x.id <> o.id AND x.status IN ('READY', 'PICKED_UP')
     AND o.status IN ('READY', 'PICKED_UP')
     AND (x.status = 'PICKED_UP' OR o.status <> 'PICKED_UP')
     AND x.assigned_at < o.assigned_at), '[]'::jsonb) AS stops_ahead
FROM orders o
JOIN restaurants r ON r.id = o.restaurant_id
JOIN users u ON u.id = o.restaurant_id
LEFT JOIN users ru ON ru.id = o.rider_id
WHERE o.id = ANY($1::text[])
"""


@dataclass
class OrderView:
    row: Record
    rider: RiderPosition | None

    @property
    def status(self) -> str:
        return self.row["status"]

    @property
    def finished(self) -> bool:
        return self.status in ("DELIVERED", "CANCELLED")

    @property
    def rider_active(self) -> bool:
        return self.row["rider_id"] is not None and not self.finished

    def eta_seconds(self) -> int | None:
        """Seconds until delivery, or None when there is nothing to predict."""
        o = self.row
        if self.finished or o["payment_status"] != "PAID":
            return None
        now = datetime.now(UTC)
        pickup, drop = (o["pickup_lat"], o["pickup_lng"]), (o["drop_lat"], o["drop_lng"])
        ahead = [tuple(p) for p in o["stops_ahead"]]
        if self.status == "PICKED_UP":
            start = (self.rider.lat, self.rider.lng) if self.rider else pickup
            return round(route_s([start, *ahead, drop], self.rider.kmh if self.rider else None))
        if o["rider_id"] and self.rider:
            return round(route_s([(self.rider.lat, self.rider.lng), pickup, *ahead, drop], self.rider.kmh))
        due = o["ready_due_at"] or now + timedelta(minutes=o["prep_minutes"])
        cooking = 0 if self.status == "READY" else max(0, (due - now).total_seconds())
        # Riders are only called when food is ready, so the approach comes after cooking.
        return round(cooking + DISPATCH_ALLOWANCE_S + APPROACH_ALLOWANCE_S + HANDOVER_S + route_s([pickup, drop]))

    def rider_json(self) -> Json | None:
        if not self.rider_active:
            return None
        body: Json = {"id": self.row["rider_id"], "name": self.row["rider_name"], "location": None, "online": False}
        if self.rider:
            body |= {
                "location": {"lat": self.rider.lat, "lng": self.rider.lng},
                "location_at": datetime.fromtimestamp(self.rider.at, UTC),
                "online": self.rider.online,
            }
        return body

    def tracking_json(self) -> Json:
        eta = self.eta_seconds()
        rider = self.rider_json()
        return {
            "order_id": self.row["id"],
            "status": self.status,
            "rider": rider,
            "location": rider["location"] if rider else None,
            "eta_seconds": eta,
            "eta_minutes": None if eta is None else max(1, round(eta / 60)),
            "estimated_delivery_at": None if eta is None else datetime.now(UTC) + timedelta(seconds=eta),
            "at": datetime.now(UTC),
        }

    def order_json(self) -> Json:
        o, live = self.row, self.tracking_json()
        return {
            "id": o["id"],
            "status": o["status"],
            "total": float(o["total"]),
            "currency": "INR",
            "payment_status": o["payment_status"],
            "items": o["items"],
            "customer_id": o["customer_id"],
            "restaurant_id": o["restaurant_id"],
            "rider_id": o["rider_id"],
            "pickup": {"lat": o["pickup_lat"], "lng": o["pickup_lng"]},
            "dropoff": {"lat": o["drop_lat"], "lng": o["drop_lng"], "address": o["address"]},
            "rider": live["rider"],
            "eta_seconds": live["eta_seconds"],
            "batched": o["batched"],
            "placed_at": o["placed_at"],
            "accepted_at": o["accepted_at"],
            "promised_at": o["promised_at"],
            "ready_at": o["ready_at"],
            "assigned_at": o["assigned_at"],
            "picked_up_at": o["picked_up_at"],
            "delivered_at": o["delivered_at"],
            "cancelled_at": o["cancelled_at"],
            "cancel_reason": o["cancel_reason"],
        }


async def load_many(conn: Conn, order_ids: list[str]) -> list[OrderView]:
    rows = await conn.fetch(_SQL, order_ids)
    riders = list({r["rider_id"] for r in rows if r["rider_id"]})
    where = await store.positions(riders) if riders else {}
    by_id = {r["id"]: OrderView(r, where.get(r["rider_id"])) for r in rows}
    return [by_id[i] for i in order_ids if i in by_id]


async def load(conn: Conn, order_id: str) -> OrderView | None:
    found = await load_many(conn, [order_id])
    return found[0] if found else None
