"""Dispatch worker process: drains the queue and marks silent riders offline. Run as many as you like."""

import asyncio
import contextlib
import logging
import random
import signal
from datetime import timedelta

import asyncpg

from app import cache, db
from app.config import get_settings
from app.dispatch import matcher, offers, queue
from app.geo import store
from app.ids import new_id

log = logging.getLogger("tomato.worker")
POLL_S = 0.5  # safety net for a missed NOTIFY, and the precision of offer timeouts


async def step(conn: db.Conn) -> str:
    """Handle at most one due job in one transaction. Returns what happened, 'idle' when nothing is due."""
    settings = get_settings()
    order_id = None
    try:
        async with conn.transaction():
            job = await queue.claim(conn)
            if job is None:
                return "idle"
            order_id = job["order_id"]
            # Requests lock the order first and the job second. Never wait here, or we could deadlock with them.
            order = await conn.fetchrow("SELECT * FROM orders WHERE id = $1 FOR UPDATE SKIP LOCKED", order_id)
            if order is None:
                return "busy"
            if order["status"] != "READY" or order["rider_id"] is not None:
                await queue.remove(conn, order_id)
                return "done"

            pending = await conn.fetchrow(
                """SELECT id, expires_at <= now() AS late, extract(epoch FROM expires_at - now())::float8 AS left
                   FROM offers WHERE order_id = $1 AND status = 'PENDING' FOR UPDATE""",
                order_id,
            )
            if pending and not pending["late"]:
                await queue.reschedule(conn, order_id, pending["left"], round_=job["round"], attempt=job["attempt"])
                return "waiting"
            if pending:
                # Commit the release on its own: holding one rider while reserving another invites deadlocks.
                await offers.expire(conn, pending["id"])
                await queue.reschedule(conn, order_id, 0, round_=job["round"], attempt=job["attempt"])
                return "expired"

            search = await matcher.pick(conn, order, job["round"], job["attempt"])
            if search.match is None:
                start_over = search.exhausted and search.skipped_tried
                await queue.reschedule(
                    conn,
                    order_id,
                    min(1 + 0.2 * job["attempt"], 3),
                    round_=job["round"] + start_over,
                    attempt=job["attempt"] + 1,
                )
                return "no_rider"
            if not await offers.reserve_slot(conn, search.match.rider_id):
                # Another worker filled this rider between our read and our update.
                await queue.reschedule(conn, order_id, 0.02, round_=job["round"], attempt=job["attempt"])
                return "contended"
            await conn.execute(
                """INSERT INTO offers (id, order_id, rider_id, round, distance_m, reason, expires_at)
                   VALUES ($1,$2,$3,$4,$5,$6, now() + $7)""",
                new_id("off"),
                order_id,
                search.match.rider_id,
                job["round"],
                round(search.match.distance_m),
                search.match.reason,
                timedelta(seconds=settings.offer_ttl_seconds),
            )
            await queue.reschedule(
                conn, order_id, settings.offer_ttl_seconds, round_=job["round"], attempt=job["attempt"]
            )
            return "offered"
    except (asyncpg.PostgresError, OSError):
        raise
    except Exception:
        log.exception("dispatch of %s failed", order_id)
        if order_id:  # push it back, so one bad job cannot block the head of the queue
            await conn.execute(
                "UPDATE dispatch_jobs SET run_at = now() + interval '3 seconds' WHERE order_id = $1", order_id
            )
        return "failed"


async def drain(wake: asyncio.Event) -> None:
    while True:
        try:
            async with db.pool().acquire() as conn:
                result = await step(conn)
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError):
            log.exception("database trouble, retrying")
            await asyncio.sleep(0.5 + random.random())
            continue
        if result == "idle":
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), POLL_S)
        elif result == "busy":
            await asyncio.sleep(0.02)


async def listen(wake: asyncio.Event) -> None:
    def notified(*_):
        wake.set()  # releases everyone waiting right now
        wake.clear()

    while True:
        try:
            conn = await asyncpg.connect(get_settings().database_url)
            try:
                await conn.add_listener(queue.CHANNEL, notified)
                while not conn.is_closed():
                    await asyncio.sleep(5)
                    await conn.execute("SELECT 1")
            finally:
                await conn.close()
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError):
            log.warning("LISTEN connection lost; polling continues")
            await asyncio.sleep(1)


async def sweep() -> None:
    while True:
        try:
            gone = await store.sweep_offline()
            if gone:
                log.info("%d riders went offline", len(gone))
        except Exception:
            log.exception("offline sweep failed")
        await asyncio.sleep(min(5, get_settings().rider_offline_seconds / 4))


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    await db.connect()
    # The web service runs migrations; wait for it on a first deploy.
    while not await db.pool().fetchval("SELECT to_regclass('public.payment_events') IS NOT NULL"):
        log.info("waiting for migrations")
        await asyncio.sleep(1)
    wake, stop = asyncio.Event(), asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    tasks = [asyncio.create_task(drain(wake)) for _ in range(get_settings().worker_concurrency)]
    tasks += [asyncio.create_task(listen(wake)), asyncio.create_task(sweep())]
    stopper = asyncio.create_task(stop.wait())
    log.info("dispatch worker started")
    done, _ = await asyncio.wait([stopper, *tasks], return_when=asyncio.FIRST_COMPLETED)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await db.close()
    await cache.close()
    for task in done - {stopper}:
        task.result()  # a loop must never end by itself: crash so the platform restarts us


if __name__ == "__main__":
    asyncio.run(main())
