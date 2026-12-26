"""One Redis subscription connection per web process, fanned out to every open stream."""

import asyncio
import json
import logging

from redis.exceptions import RedisError

from app.cache import redis

log = logging.getLogger("tomato.tracking")


class Hub:
    def __init__(self):
        self._listeners: dict[str, set[asyncio.Queue]] = {}
        self._lock = asyncio.Lock()
        self._background: set[asyncio.Task] = set()

    async def start(self) -> None:
        self._pubsub = redis().pubsub(ignore_subscribe_messages=True)
        await self._pubsub.subscribe("tracking:keepalive")
        self._reader = asyncio.create_task(self._read())

    async def stop(self) -> None:
        self._reader.cancel()
        await asyncio.gather(self._reader, return_exceptions=True)
        await self._pubsub.aclose()

    async def add(self, channel: str, queue: asyncio.Queue) -> None:
        async with self._lock:
            listeners = self._listeners.setdefault(channel, set())
            if not listeners:
                await self._pubsub.subscribe(channel)
            listeners.add(queue)

    def drop(self, channel: str, queue: asyncio.Queue) -> None:
        """Safe to call while the stream's task is being cancelled."""
        self._listeners.get(channel, set()).discard(queue)
        task = asyncio.create_task(self._forget(channel))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _forget(self, channel: str) -> None:
        async with self._lock:
            if channel in self._listeners and not self._listeners[channel]:
                del self._listeners[channel]
                try:
                    await self._pubsub.unsubscribe(channel)
                except RedisError:
                    log.warning("could not unsubscribe from %s", channel)

    async def _read(self) -> None:
        while True:
            try:
                message = await self._pubsub.get_message(timeout=5)
            except (RedisError, OSError):
                # The client resubscribes on reconnect; stream heartbeats cover the gap.
                log.warning("tracking subscription lost, reconnecting")
                await asyncio.sleep(1)
                continue
            if not message:
                continue
            body = json.loads(message["data"])
            for queue in self._listeners.get(message["channel"], ()):
                if queue.full():
                    queue.get_nowait()  # a slow client misses old positions, never blocks others
                queue.put_nowait(body)


hub = Hub()
