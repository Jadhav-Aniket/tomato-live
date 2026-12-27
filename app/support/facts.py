"""The read-only tools behind support answers. Access comes from the caller's token, never from tool arguments."""

from app.db import Json, pool
from app.ops import delays
from app.orders import view
from app.orders.access import can_see
from app.security import Principal

MEANING = {
    "PLACED": "placed, not yet accepted by the restaurant",
    "ACCEPTED": "accepted, the restaurant is preparing it",
    "READY": "cooked and waiting to be picked up",
    "PICKED_UP": "picked up, the rider is on the way to the customer",
    "DELIVERED": "delivered",
    "CANCELLED": "cancelled",
}


def _meaning(status: str, rider_assigned: bool) -> str:
    if status == "READY":
        who = "a rider is assigned and coming to collect it" if rider_assigned else "we are still finding a rider"
        return f"cooked and ready; {who}"
    return MEANING[status]


class NoAccess(Exception):
    pass


class Facts:
    def __init__(self, user: Principal):
        self.user = user
        self.used: list[Json] = []

    async def view(self, order_id: str) -> view.OrderView:
        async with pool().acquire() as conn:
            found = await view.load(conn, order_id)
            # Same answer for "missing" and "not yours", so ids cannot be probed through chat.
            if found is None or not await can_see(conn, self.user, found.row):
                raise NoAccess(order_id)
            return found

    async def latest_order_id(self) -> str | None:
        column = {"customer": "customer_id", "restaurant": "restaurant_id", "rider": "rider_id"}.get(self.user.role)
        if column is None:
            return None
        return await pool().fetchval(
            f"""SELECT id FROM orders WHERE {column} = $1
                ORDER BY status IN ('DELIVERED', 'CANCELLED'), placed_at DESC LIMIT 1""",
            self.user.id,
        )

    async def list_my_orders(self) -> Json:
        column = {"customer": "customer_id", "restaurant": "restaurant_id", "rider": "rider_id"}.get(self.user.role)
        if column is None:
            return {"orders": []}
        rows = await pool().fetch(
            f"SELECT id, status, items, placed_at FROM orders WHERE {column} = $1 ORDER BY placed_at DESC LIMIT 10",
            self.user.id,
        )
        return {
            "orders": [
                {
                    "order_id": r["id"],
                    "status": r["status"],
                    "items": [f"{i['quantity']} x {i['name']}" for i in r["items"]],
                }
                for r in rows
            ]
        }

    async def get_order_status(self, order_id: str) -> Json:
        found = await self.view(order_id)
        live = found.tracking_json()
        rider = live["rider"]
        return {
            "order_id": order_id,
            "status": found.status,
            "status_meaning": _meaning(found.status, rider is not None),
            "payment_status": found.row["payment_status"],
            "restaurant": found.row["restaurant_name"],
            "rider_assigned": rider is not None,
            "rider_name": rider["name"] if rider else None,
            "rider_location_is_live": rider["online"] if rider else None,
            "eta_minutes": live["eta_minutes"],
            "cancel_reason": found.row["cancel_reason"],
        }

    async def get_order_timeline(self, order_id: str) -> Json:
        found = await self.view(order_id)
        rows = await pool().fetch("SELECT type, at FROM order_events WHERE order_id = $1 ORDER BY id", order_id)
        now = found.row["db_now"]
        return {
            "order_id": order_id,
            "events": [
                {"event": r["type"], "happened_minutes_ago": max(0, round((now - r["at"]).total_seconds() / 60))}
                for r in rows
            ],
        }

    async def get_delay_analysis(self, order_id: str) -> Json:
        found = await self.view(order_id)
        return {"order_id": order_id, "status": found.status, **delays.classify(found).json()}

    async def call(self, name: str, arguments: Json) -> Json:
        tool = {
            "list_my_orders": self.list_my_orders,
            "get_order_status": self.get_order_status,
            "get_order_timeline": self.get_order_timeline,
            "get_delay_analysis": self.get_delay_analysis,
        }[name]
        result = await tool(**arguments)
        self.used.append({"tool": name, "arguments": arguments})
        return result
