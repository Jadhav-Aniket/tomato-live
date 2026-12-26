"""G1: the guarantees that must hold whatever the timing. Three worker processes run throughout."""

import asyncio
import os
import random
import subprocess
import sys

import asyncpg
import pytest

from app.db import pool
from tests.conftest import OFFER_TTL


@pytest.fixture(scope="module", autouse=True)
async def rival_workers(stack):
    procs = [subprocess.Popen([sys.executable, "-m", "app.dispatch.worker"]) for _ in range(2)]
    yield
    for proc in procs:
        proc.terminate()
    for proc in procs:
        proc.wait(15)


async def check_invariants(orders, riders):
    order_ids, rider_ids = [o["id"] for o in orders], [r["id"] for r in riders]
    doubled = await pool().fetch(
        "SELECT order_id FROM offers WHERE order_id = ANY($1) AND status='ACCEPTED' GROUP BY 1 HAVING count(*) > 1",
        order_ids,
    )
    assert not doubled
    wrong = await pool().fetch(
        """SELECT r.id, r.load, r.capacity FROM riders r WHERE r.id = ANY($1) AND (r.load > r.capacity OR r.load <>
             (SELECT count(*) FROM offers f WHERE f.rider_id = r.id AND f.status = 'PENDING')
           + (SELECT count(*) FROM orders o WHERE o.rider_id = r.id AND o.status IN ('READY', 'PICKED_UP')))""",
        rider_ids,
    )
    assert not wrong


async def test_fifty_parallel_accepts_of_one_offer(world):
    await world.actors(riders=1)
    rider = world.riders[0]
    await world.ping(rider)
    order = await world.ready()
    offer = await world.wait_offer(rider)
    replies = await asyncio.gather(*(world.accept(rider, offer) for _ in range(50)))
    assert {r.status_code for r in replies} == {200}
    events = await pool().fetchval(
        "SELECT count(*) FROM order_events WHERE order_id=$1 AND type='RIDER_ASSIGNED'", order["id"]
    )
    assert events == 1
    await check_invariants([order], [rider])


async def test_many_orders_never_overfill_one_rider(world):
    await world.actors(riders=1, capacity=3)
    rider = world.riders[0]
    await world.ping(rider)
    orders = await asyncio.gather(*(world.ready() for _ in range(20)))
    held = set()
    for _ in range(30):
        await world.ping(rider)
        for offer in await world.offers(rider):
            if (await world.accept(rider, offer)).status_code == 200:
                held.add(offer["order_id"])
        await check_invariants(orders, [rider])
        assert len(held) <= 3
        await asyncio.sleep(0.05)
    assert len(held) == 3


async def test_crowd_of_riders_and_orders(world):
    await world.actors(riders=25, restaurants=5, customers=5)
    orders = []

    async def ride(rider):
        while True:
            await world.ping(rider, world.lat + random.uniform(-0.01, 0.01), world.lng + random.uniform(-0.01, 0.01))
            for offer in await world.offers(rider):
                if random.random() < 0.15:
                    continue  # let some time out
                # Two devices press accept at once.
                a, b = await asyncio.gather(world.accept(rider, offer), world.accept(rider, offer))
                assert a.status_code == b.status_code
                if a.status_code == 200:
                    for status in ("PICKED_UP", "DELIVERED"):
                        assert (await world.status({"id": offer["order_id"]}, rider, status)).status_code == 200
            await asyncio.sleep(0.1)

    riding = [asyncio.create_task(ride(r)) for r in world.riders]
    orders = await asyncio.gather(*(
        world.ready(customer=random.choice(world.customers), restaurant=random.choice(world.restaurants)) for _ in range(60)))  # fmt: skip
    for _ in range(150):
        left = await pool().fetchval(
            "SELECT count(*) FROM orders WHERE id = ANY($1) AND status <> 'DELIVERED'", [o["id"] for o in orders]
        )
        await check_invariants_snapshot(world.riders)
        assert not [t for t in riding if t.done()], [t.exception() for t in riding if t.done()]
        if not left:
            break
        await asyncio.sleep(0.1)
    for task in riding:
        task.cancel()
    await asyncio.gather(*riding, return_exceptions=True)
    assert left == 0
    await check_invariants(orders, world.riders)


async def check_invariants_snapshot(riders):
    assert not await pool().fetchval("SELECT count(*) FROM riders WHERE id = ANY($1) AND load > capacity",
                                     [r["id"] for r in riders])  # fmt: skip


@pytest.mark.parametrize("other", ["cancel", "expiry"])
async def test_accept_races(world, other):
    """Whoever wins, order, offer and load agree afterwards."""
    await world.actors(riders=6, capacity=1)
    kitchen = world.restaurants[0]
    for rider in world.riders:
        await world.ping(rider)
    orders = await asyncio.gather(*(world.ready() for _ in range(6)))
    offers = await asyncio.gather(*(world.wait_offer(r) for r in world.riders))
    if other == "expiry":
        await asyncio.sleep(OFFER_TTL - 0.35)

    async def race(rider, offer):
        await asyncio.sleep(random.uniform(0, 0.02 if other == "cancel" else 0.5))
        return await world.accept(rider, offer)

    rivals = [world.status({"id": f["order_id"]}, kitchen, "CANCELLED") for f in offers] if other == "cancel" else []
    results = await asyncio.gather(*(race(r, f) for r, f in zip(world.riders, offers, strict=True)), *rivals)
    assert {r.status_code for r in results} <= {200, 409}
    await check_invariants(orders, world.riders)
    if other == "cancel":
        assert (
            await pool().fetchval("SELECT sum(load) FROM riders WHERE id = ANY($1)", [r["id"] for r in world.riders])
            == 0
        )


async def test_database_refuses_what_code_must_never_do(world):
    """The last line of defence, with the application bypassed."""
    await world.actors(riders=2, capacity=1)
    order = await world.order()
    a, b = (r["id"] for r in world.riders)
    insert = """INSERT INTO offers (id, order_id, rider_id, status, round, distance_m, reason, expires_at)
                VALUES (gen_random_uuid()::text, $1, $2, $3, 1, 1, 'nearest', now())"""
    for status in ("PENDING", "ACCEPTED"):
        await pool().execute(insert, order["id"], a, status)
        with pytest.raises(asyncpg.UniqueViolationError):
            await pool().execute(insert, order["id"], b, status)
    with pytest.raises(asyncpg.CheckViolationError):
        await pool().execute("UPDATE riders SET load = 2 WHERE id = $1", a)


async def test_killed_worker_loses_nothing(world):
    """SIGKILL an extra worker over and over while orders are dispatched."""
    await world.actors(riders=10)
    for rider in world.riders:
        await world.ping(rider)

    async def chaos():
        while True:
            proc = subprocess.Popen([sys.executable, "-m", "app.dispatch.worker"], env=os.environ)
            try:
                await asyncio.sleep(0.6 + random.random() * 0.3)
            finally:
                proc.kill()
                proc.wait()

    killer = asyncio.create_task(chaos())
    try:
        orders = []
        for _ in range(15):
            orders.append(await world.ready())
            await asyncio.sleep(0.1)
        got = set()
        for _ in range(60):
            for rider in world.riders:
                for offer in await world.offers(rider):
                    if (await world.accept(rider, offer)).status_code == 200:
                        got.add(offer["order_id"])
            if len(got) == 15:
                break
            await asyncio.gather(*(world.ping(r) for r in world.riders))
            await asyncio.sleep(0.1)
    finally:
        killer.cancel()
        await asyncio.gather(killer, return_exceptions=True)
    assert len(got) == 15
    await check_invariants(orders, world.riders)
