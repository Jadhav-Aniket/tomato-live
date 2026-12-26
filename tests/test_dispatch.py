"""Who gets the order: nearest first, timeouts, offline riders, batching and surge."""

import asyncio

from app.db import pool
from tests.conftest import OFFER_TTL, OFFLINE_AFTER


async def test_nearest_rider_first_then_next_after_timeout(world):
    await world.actors(riders=3)
    near, mid, far = world.riders
    at = world.restaurant_at
    for rider, offset in ((near, 0.001), (mid, 0.004), (far, 0.008)):
        await world.ping(rider, at["lat"] + offset, at["lng"])
    order = await world.ready()
    first = await world.wait_offer(near)
    assert not await world.offers(mid) and not await world.offers(far)
    await asyncio.sleep(OFFER_TTL)
    late = await world.accept(near, first)
    assert late.status_code == 409 and late.json()["error"]["code"] == "OFFER_EXPIRED"
    second = await world.wait_offer(mid)
    declined = await world.call("POST", f"/api/riders/{mid['id']}/offers/{second['offer_id']}/decline", mid)
    assert declined.status_code == 200
    third = await world.wait_offer(far)
    stolen = await world.call("POST", f"/api/riders/{near['id']}/offers/{third['offer_id']}/accept", near)
    assert stolen.status_code == 403
    assert (await world.accept(far, third)).status_code == 200
    assert (await world.get(order))["rider_id"] == far["id"]
    loads = await pool().fetch("SELECT id, load FROM riders WHERE id = ANY($1)", [r["id"] for r in world.riders])
    assert {r["id"]: r["load"] for r in loads} == {near["id"]: 0, mid["id"]: 0, far["id"]: 1}


async def test_lone_rider_is_asked_again(world):
    await world.actors(riders=1)
    rider = world.riders[0]
    await world.ping(rider)
    await world.ready()
    first = await world.wait_offer(rider)
    await asyncio.sleep(OFFER_TTL)
    await world.ping(rider)
    again = await world.wait_offer(rider)
    assert again["offer_id"] != first["offer_id"]


async def test_search_widens_and_waits_for_a_rider(world):
    await world.actors(restaurants=1)
    order = await world.ready()  # nobody is around yet
    await asyncio.sleep(0.5)
    await world.actors(riders=2, restaurants=0, customers=0, away=5)
    six_km, too_far = world.riders
    at = world.restaurant_at
    await world.ping(too_far, at["lat"] + 0.2, at["lng"])
    await world.ping(six_km, at["lat"] + 6000 / 111_320, at["lng"])
    offer = await world.wait_offer(six_km)
    assert offer["order_id"] == order["id"] and offer["distance_m"] > 5000


async def test_silent_rider_goes_offline(world):
    await world.actors(riders=2)
    silent, alive = world.riders
    at = world.restaurant_at
    await world.ping(silent, at["lat"], at["lng"])
    state = f"/api/riders/{silent['id']}"
    assert (await world.call("GET", state, silent)).json()["online"] is True
    await asyncio.sleep(OFFLINE_AFTER + 0.2)
    assert (await world.call("GET", state, silent)).json()["online"] is False
    await world.ping(alive, at["lat"] + 0.02, at["lng"])
    await world.ready()
    await world.wait_offer(alive)
    assert not await world.offers(silent)
    await world.ping(silent, at["lat"], at["lng"])
    assert (await world.call("GET", state, silent)).json()["online"] is True


async def test_cancelling_frees_the_rider(world):
    await world.actors(riders=1, capacity=1)
    rider, kitchen = world.riders[0], world.restaurants[0]
    await world.ping(rider)
    order = await world.ready()
    offer = await world.wait_offer(rider)
    await world.status(order, kitchen, "CANCELLED")
    assert not await world.offers(rider)
    r = await world.accept(rider, offer)
    assert r.status_code == 409 and r.json()["error"]["code"] == "OFFER_CLOSED"
    second = await world.ready()
    assert (await world.accept(rider, await world.wait_offer(rider))).status_code == 200
    await world.status(second, kitchen, "CANCELLED")
    assert await pool().fetchval("SELECT load FROM riders WHERE id=$1", rider["id"]) == 0


async def test_batching_prefers_the_rider_already_collecting(world):
    await world.actors(riders=2)
    busy, free = world.riders
    at = world.restaurant_at
    drop = {"lat": at["lat"] + 0.02, "lng": at["lng"]}
    await world.ping(busy, at["lat"] + 0.004, at["lng"])
    await world.ready(dropoff=drop)
    assert (await world.accept(busy, await world.wait_offer(busy))).status_code == 200
    await world.ping(free, at["lat"] + 0.001, at["lng"])  # closer, but idle
    same_way = await world.ready(dropoff={"lat": drop["lat"] + 0.002, "lng": drop["lng"]})
    offer = await world.wait_offer(busy)
    assert offer["order_id"] == same_way["id"] and offer["reason"] == "batched"
    assert (await world.accept(busy, offer)).status_code == 200
    body = await world.get(same_way)
    assert body["batched"] is True and body["eta_seconds"] > 0
    await world.ready(dropoff={"lat": at["lat"] - 0.03, "lng": at["lng"]})  # the other way
    assert (await world.wait_offer(free))["reason"] == "nearest"


async def test_surge_searches_the_whole_radius_at_once(world, admin):
    await world.actors()
    orders = [await world.ready() for _ in range(8)]
    areas = (await world.call("GET", "/api/ops/surge", admin)).json()["areas"]
    here = [a for a in areas if abs(a["lat"] - world.restaurant_at["lat"]) < 0.001]
    assert here[0]["active"] is True and here[0]["waiting_orders"] == len(orders)


async def test_responsive_rider_beats_a_closer_silent_one(world):
    await world.actors(riders=2)
    quiet, active = world.riders
    at = world.restaurant_at
    await world.ping(quiet, at["lat"], at["lng"])
    await asyncio.sleep(3.2)
    await world.ping(active, at["lat"] + 0.01, at["lng"])
    await world.ready()
    await world.wait_offer(active)
    assert not await world.offers(quiet)
