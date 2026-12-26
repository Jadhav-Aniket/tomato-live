"""Redis pub/sub messages. They only say "look again": Postgres stays the source of truth."""

import json
import logging

from redis.exceptions import RedisError

from app.cache import redis

log = logging.getLogger("tomato.events")


def order_channel(order_id: str) -> str:
    return f"order:{order_id}"


def rider_channel(rider_id: str) -> str:
    return f"rider-live:{rider_id}"


async def order_changed(order_id: str) -> None:
    """Call after commit. A lost message is repaired by the tracking heartbeat."""
    try:
        await redis().publish(order_channel(order_id), json.dumps({"kind": "order"}))
    except RedisError:
        log.warning("could not publish change of %s", order_id)
