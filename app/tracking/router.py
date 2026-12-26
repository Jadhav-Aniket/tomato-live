import asyncio
import json
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse

from app.db import pool
from app.events import order_channel, rider_channel
from app.geo.store import RiderPosition
from app.orders import view
from app.orders.access import can_see, forbidden, not_found
from app.security import Principal, current_user_or_query
from app.tracking.hub import hub

router = APIRouter(prefix="/api/orders", tags=["tracking"])
REFRESH_S = 10


def sse(event: str, number: int, found: view.OrderView) -> str:
    body = {"type": event, **found.tracking_json()}
    return f"id: {number}\nevent: {event}\ndata: {json.dumps(jsonable_encoder(body))}\n\n"


async def _load(order_id: str) -> view.OrderView:
    async with pool().acquire() as conn:
        return await view.load(conn, order_id)


async def stream(order_id: str) -> AsyncIterator[str]:
    inbox: asyncio.Queue = asyncio.Queue(100)
    channels: set[str] = set()

    async def follow(wanted: set[str]) -> None:
        for channel in wanted - channels:
            await hub.add(channel, inbox)
            channels.add(channel)
        for channel in channels - wanted:
            hub.drop(channel, inbox)
            channels.discard(channel)

    def wanted(found: view.OrderView) -> set[str]:
        rider = {rider_channel(found.row["rider_id"])} if found.rider_active else set()
        return {order_channel(order_id)} | rider

    try:
        # Subscribe first, read second: a change in between is delivered instead of lost.
        await follow({order_channel(order_id)})
        found = await _load(order_id)
        await follow(wanted(found))
        number = 1
        yield "retry: 2000\n\n" + sse("snapshot", number, found)
        refresh_at = time.monotonic() + REFRESH_S
        while not found.finished:
            try:
                async with asyncio.timeout_at(
                    asyncio.get_running_loop().time() + max(0, refresh_at - time.monotonic())
                ):
                    message = await inbox.get()
            except TimeoutError:
                message = {"kind": "refresh"}
            event = "location"
            if message["kind"] == "location":
                found.rider = RiderPosition(message["lat"], message["lng"], message["at"], message.get("kmh"), True)
            elif message["kind"] == "offline":
                if found.rider:
                    found.rider = replace(found.rider, online=False)
            else:
                # Re-reading on a timer also repairs anything pub/sub dropped.
                before = (found.status, found.row["rider_id"], found.row["payment_status"])
                found = await _load(order_id)
                await follow(wanted(found))
                refresh_at = time.monotonic() + REFRESH_S
                changed = before != (found.status, found.row["rider_id"], found.row["payment_status"])
                event = "status" if changed else "eta"
            number += 1
            yield sse(event, number, found)
    finally:
        for channel in channels:
            hub.drop(channel, inbox)


@router.get(
    "/{order_id}/track",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}, "description": "Events: snapshot, status, location, eta"}},
)
async def track(order_id: str, user: Annotated[Principal, Depends(current_user_or_query)]):
    """Server-Sent Events. Sends `snapshot` at once, `status` on every change, `location` on every rider ping and
    `eta` at least every 10 seconds. Every event carries status, rider, location and eta_seconds.
    The stream ends after DELIVERED or CANCELLED."""
    async with pool().acquire() as conn:
        order = await conn.fetchrow(
            "SELECT id, customer_id, restaurant_id, rider_id FROM orders WHERE id = $1", order_id
        )
        if order is None:
            raise not_found(order_id)
        if not await can_see(conn, user, order):
            raise forbidden()
    return StreamingResponse(
        stream(order_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )
