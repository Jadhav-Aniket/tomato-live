"""Offer lifecycle. Locks are always taken in the order: order, then offer, then rider."""

from app import events
from app.db import Conn, Record, pool
from app.dispatch import queue
from app.errors import ApiError
from app.security import Principal


async def reserve_slot(conn: Conn, rider_id: str) -> bool:
    """Take one unit of capacity. The row lock makes parallel workers re-check load one after another."""
    return (
        await conn.fetchval(
            "UPDATE riders SET load = load + 1 WHERE id = $1 AND load < capacity RETURNING true", rider_id
        )
        is True
    )


async def release_slot(conn: Conn, rider_id: str) -> None:
    await conn.execute("UPDATE riders SET load = load - 1 WHERE id = $1", rider_id)


async def _close(conn: Conn, offer_id: str, status: str) -> bool:
    """Leave PENDING exactly once, giving the slot back exactly once."""
    rider_id = await conn.fetchval(
        "UPDATE offers SET status = $2, responded_at = now() WHERE id = $1 AND status = 'PENDING' RETURNING rider_id",
        offer_id,
        status,
    )
    if rider_id is None:
        return False
    await release_slot(conn, rider_id)
    return True


async def expire(conn: Conn, offer_id: str) -> None:
    await _close(conn, offer_id, "EXPIRED")


async def revoke_pending(conn: Conn, order_id: str) -> None:
    offer_id = await conn.fetchval("SELECT id FROM offers WHERE order_id = $1 AND status = 'PENDING'", order_id)
    if offer_id:
        await _close(conn, offer_id, "REVOKED")


async def _lock(conn: Conn, user: Principal, rider_id: str, offer_id: str) -> tuple[Record, Record]:
    order_id = await conn.fetchval("SELECT order_id FROM offers WHERE id = $1", offer_id)
    if order_id is None:
        raise ApiError(404, "OFFER_NOT_FOUND", "There is no offer with this id.")
    order = await conn.fetchrow("SELECT * FROM orders WHERE id = $1 FOR UPDATE", order_id)
    offer = await conn.fetchrow(
        "SELECT *, clock_timestamp() >= expires_at AS late FROM offers WHERE id = $1 FOR UPDATE", offer_id
    )
    if offer["rider_id"] != rider_id:
        raise ApiError(403, "NOT_YOUR_OFFER", "This offer was made to another rider.")
    return order, offer


def _no_longer_open(offer: Record) -> ApiError:
    if offer["status"] == "EXPIRED" or (offer["status"] == "PENDING" and offer["late"]):
        return ApiError(
            409, "OFFER_EXPIRED", "The time to accept this offer has passed.", {"expired_at": offer["expires_at"]}
        )
    return ApiError(
        409, "OFFER_CLOSED", f"This offer is already {offer['status'].lower()}.", {"status": offer["status"]}
    )


async def accept(user: Principal, rider_id: str, offer_id: str) -> Record:
    async with pool().acquire() as conn, conn.transaction():
        order, offer = await _lock(conn, user, rider_id, offer_id)
        if offer["status"] == "ACCEPTED" and order["rider_id"] == rider_id:
            return offer  # a retried request
        # The database clock decides, even if the worker has not processed the timeout yet.
        if offer["status"] != "PENDING" or offer["late"]:
            raise _no_longer_open(offer)
        if order["status"] != "READY" or order["rider_id"] is not None:
            raise ApiError(409, "ORDER_NOT_AVAILABLE", "This order no longer needs a rider.")
        await conn.execute("UPDATE offers SET status = 'ACCEPTED', responded_at = now() WHERE id = $1", offer_id)
        await conn.execute(
            "UPDATE orders SET rider_id = $2, assigned_at = now(), batched = $3 WHERE id = $1",
            order["id"],
            rider_id,
            offer["reason"] == "batched",
        )
        await queue.remove(conn, order["id"])
        await conn.execute(
            "INSERT INTO order_events (order_id, type, actor_role, actor_id, data) VALUES ($1,'RIDER_ASSIGNED','rider',$2,$3)",
            order["id"],
            rider_id,
            {"offer_id": offer_id, "distance_m": offer["distance_m"], "reason": offer["reason"]},
        )
    # The slot reserved at offer time simply becomes the active order's slot.
    await events.order_changed(order["id"])
    return offer


async def decline(user: Principal, rider_id: str, offer_id: str) -> Record:
    async with pool().acquire() as conn, conn.transaction():
        order, offer = await _lock(conn, user, rider_id, offer_id)
        if offer["status"] == "DECLINED":
            return offer
        if offer["status"] != "PENDING" or offer["late"]:
            raise _no_longer_open(offer)
        await _close(conn, offer_id, "DECLINED")
        await queue.enqueue(conn, order["id"])
    return offer
