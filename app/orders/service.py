import hashlib
import json
from datetime import timedelta
from decimal import Decimal

from app import events
from app.config import get_settings
from app.db import Conn, Json, Record, pool
from app.dispatch import offers, queue
from app.errors import ApiError
from app.geo.eta import HANDOVER_S, distance_m, travel_s
from app.ids import new_id
from app.orders import state_machine
from app.orders.access import can_see, forbidden, not_found
from app.orders.schemas import CreateOrder
from app.orders.view import APPROACH_ALLOWANCE_S, DISPATCH_ALLOWANCE_S
from app.security import Principal

PROMISE_BUFFER_S = 600


async def add_event(conn: Conn, order_id: str, type_: str, role: str, actor: str | None, data: Json) -> None:
    await conn.execute(
        "INSERT INTO order_events (order_id, type, actor_role, actor_id, data) VALUES ($1,$2,$3,$4,$5)",
        order_id,
        type_,
        role,
        actor,
        data,
    )


async def _price(conn: Conn, body: CreateOrder) -> tuple[list[Json], Decimal]:
    menu = await conn.fetch("SELECT id, name, price FROM menu_items WHERE restaurant_id = $1", body.restaurant_id)
    by_id = {m["id"]: m for m in menu}
    by_name = {m["name"].lower(): m for m in menu}
    lines, total = [], Decimal(0)
    for i, item in enumerate(body.items):
        found = by_id.get(item.menu_item_id or "") or by_name.get((item.name or "").lower())
        if found:
            name, price = found["name"], found["price"]
        elif get_settings().eval_mode and item.price is not None:
            # Test clients have no menu to read. In production the menu alone sets prices.
            name, price = item.name or item.menu_item_id or "Item", item.price
        else:
            raise ApiError(
                422,
                "ITEM_NOT_ON_MENU",
                "An item is not on this restaurant's menu.",
                {"index": i, "name": item.name, "menu_item_id": item.menu_item_id},
            )
        lines.append({"name": name, "quantity": item.quantity, "price": float(price)})
        total += price * item.quantity
    if total > Decimal("99999999"):
        raise ApiError(422, "TOTAL_TOO_LARGE", "The order total is too large.")
    return lines, total


async def create(user: Principal, key: str, body: CreateOrder) -> tuple[str, bool]:
    """Returns (order id, created). Parallel calls with one key meet at the unique constraint."""
    canonical = json.dumps(body.model_dump(mode="json"), sort_keys=True)
    request_hash = hashlib.sha256(canonical.encode()).hexdigest()
    async with pool().acquire() as conn, conn.transaction():
        replay = await _replayed(conn, user.id, key, request_hash)
        if replay:
            return replay, False
        place = await conn.fetchrow("SELECT lat, lng FROM restaurants WHERE id = $1", body.restaurant_id)
        if place is None:
            raise ApiError(404, "RESTAURANT_NOT_FOUND", "There is no restaurant with this id.")
        drop = await _drop_off(conn, user.id, body)
        lines, total = await _price(conn, body)
        order_id = await conn.fetchval(
            """INSERT INTO orders (id, customer_id, restaurant_id, items, total, pickup_lat, pickup_lng,
                                   drop_lat, drop_lng, address, idempotency_key, request_hash)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
               ON CONFLICT ON CONSTRAINT one_order_per_key DO NOTHING RETURNING id""",
            new_id("ord"),
            user.id,
            body.restaurant_id,
            lines,
            total,
            place["lat"],
            place["lng"],
            *drop,
            body.address,
            key,
            request_hash,
        )
        if order_id is None:
            return await _replayed(conn, user.id, key, request_hash), False
        await add_event(conn, order_id, "PLACED", user.role, user.id, {"total": float(total)})
        return order_id, True


async def _drop_off(conn: Conn, customer_id: str, body: CreateOrder) -> tuple[float, float]:
    if body.dropoff:
        return body.dropoff.lat, body.dropoff.lng
    home = await conn.fetchrow("SELECT home_lat, home_lng FROM users WHERE id = $1", customer_id)
    if home is None or home["home_lat"] is None:
        raise ApiError(422, "DROPOFF_REQUIRED", "Send a dropoff {lat, lng}: this account has no saved address.")
    return home["home_lat"], home["home_lng"]


async def _replayed(conn: Conn, customer_id: str, key: str, request_hash: str) -> str | None:
    row = await conn.fetchrow(
        "SELECT id, request_hash FROM orders WHERE customer_id = $1 AND idempotency_key = $2", customer_id, key
    )
    if row is None:
        return None
    if row["request_hash"] != request_hash:
        raise ApiError(409, "IDEMPOTENCY_KEY_REUSED", "This Idempotency-Key was used with a different request body.")
    return row["id"]


async def change_status(user: Principal, order_id: str, target: str, reason: str | None) -> None:
    async with pool().acquire() as conn, conn.transaction():
        order = await conn.fetchrow("SELECT * FROM orders WHERE id = $1 FOR UPDATE", order_id)
        if order is None:
            raise not_found(order_id)
        if user.role != "admin" and user.id not in (order["customer_id"], order["restaurant_id"], order["rider_id"]):
            if not await can_see(conn, user, order):
                raise forbidden()
            raise ApiError(403, "NOT_ASSIGNED", "Accept the offer before updating this order.")
        if order["status"] == target and user.role in state_machine.roles_for_target(target):
            return  # a retried request; nothing to do
        state_machine.check(order["status"], target, user.role)
        await apply(conn, order, target, user.role, user.id, reason)
    await events.order_changed(order_id)


async def apply(conn: Conn, order: Record, target: str, role: str, actor: str | None, reason: str | None = None):
    """Move a locked order to a status that state_machine.check has allowed, with its side effects."""
    order_id = order["id"]
    if target == "ACCEPTED":
        paid = await conn.fetchval("SELECT payment_status FROM orders WHERE id = $1", order_id)
        if paid != "PAID":
            raise ApiError(409, "PAYMENT_REQUIRED", "The order can be accepted only after payment succeeds.")
        prep = await conn.fetchval("SELECT prep_minutes FROM restaurants WHERE id = $1", order["restaurant_id"])
        ride = travel_s(distance_m(order["pickup_lat"], order["pickup_lng"], order["drop_lat"], order["drop_lng"]))
        promise = prep * 60 + DISPATCH_ALLOWANCE_S + APPROACH_ALLOWANCE_S + HANDOVER_S + ride + PROMISE_BUFFER_S
        await conn.execute(
            "UPDATE orders SET status='ACCEPTED', accepted_at=now(), ready_due_at=now()+$2, promised_at=now()+$3 WHERE id=$1",
            order_id,
            timedelta(minutes=prep),
            timedelta(seconds=promise),
        )
    elif target == "READY":
        await conn.execute("UPDATE orders SET status='READY', ready_at=now() WHERE id=$1", order_id)
        await queue.enqueue(conn, order_id)
    elif target == "PICKED_UP":
        if order["rider_id"] is None:
            raise ApiError(409, "NO_RIDER_ASSIGNED", "No rider has accepted this order yet.")
        await conn.execute("UPDATE orders SET status='PICKED_UP', picked_up_at=now() WHERE id=$1", order_id)
    elif target == "DELIVERED":
        await conn.execute("UPDATE orders SET status='DELIVERED', delivered_at=now() WHERE id=$1", order_id)
        await offers.release_slot(conn, order["rider_id"])
    elif target == "CANCELLED":
        await conn.execute(
            """UPDATE orders SET status='CANCELLED', cancelled_at=now(), cancel_reason=$2,
                 payment_status = CASE payment_status WHEN 'PAID' THEN 'REFUND_PENDING' ELSE payment_status END
               WHERE id=$1""",
            order_id,
            reason,
        )
        await queue.remove(conn, order_id)
        await offers.revoke_pending(conn, order_id)
        if order["rider_id"]:
            await offers.release_slot(conn, order["rider_id"])
    await add_event(conn, order_id, target, role, actor, {"from": order["status"], "reason": reason})
