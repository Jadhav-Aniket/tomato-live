import asyncio
import json

from tests.conftest import OFFLINE_AFTER


async def read_events(world, order, out, params=None, actor=None):
    headers = {} if params else {"Authorization": f"Bearer {(actor or world.customers[0])['token']}"}
    async with world.http.stream("GET", f"/api/orders/{order['id']}/track", headers=headers, params=params) as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        name = None
        async for line in r.aiter_lines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                out.append((name, json.loads(line[6:])))


async def until(out, check, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not any(check(name, body) for name, body in out):
            await asyncio.sleep(0.02)


async def test_customer_sees_the_whole_trip(world):
    await world.actors(riders=1)
    rider, at = world.riders[0], world.restaurant_at
    drop = {"lat": at["lat"] + 0.03, "lng": at["lng"]}
    order = await world.order(dropoff=drop)
    seen: list = []
    watching = asyncio.create_task(read_events(world, order, seen))
    await until(seen, lambda n, b: n == "snapshot" and b["status"] == "PLACED" and b["eta_seconds"] is None)
    await world.pay(order)
    await until(seen, lambda n, b: n == "status" and b["status"] == "ACCEPTED" and b["eta_seconds"] > 900)
    await world.ping(rider, at["lat"], at["lng"])
    await world.status(order, world.restaurants[0], "READY")
    await until(seen, lambda n, b: n == "status" and b["status"] == "READY" and b["rider"] is None)
    await world.accept(rider, await world.wait_offer(rider))
    await until(seen, lambda n, b: n == "status" and b["rider"] and b["rider"]["id"] == rider["id"])
    await world.status(order, rider, "PICKED_UP")
    for step in range(1, 7):
        lat = at["lat"] + 0.005 * step
        await world.ping(rider, lat, at["lng"])
        await until(
            seen, lambda n, b, lat=lat: n == "location" and b["location"] and abs(b["location"]["lat"] - lat) < 1e-9
        )
    etas = [b["eta_seconds"] for n, b in seen if n == "location" and b["status"] == "PICKED_UP"]
    assert etas == sorted(etas, reverse=True) and etas[0] > etas[-1] and etas[-1] < 30
    await world.status(order, rider, "DELIVERED")
    await asyncio.wait_for(watching, 5)  # the server ends the stream
    assert seen[-1][1]["status"] == "DELIVERED" and seen[-1][1]["rider"] is None


async def test_query_token_and_offline_notice(world):
    await world.actors(riders=1)
    rider = world.riders[0]
    await world.ping(rider)
    order = await world.ready()
    await world.accept(rider, await world.wait_offer(rider))
    seen: list = []
    watching = asyncio.create_task(read_events(world, order, seen, params={"token": world.customers[0]["token"]}))
    await until(seen, lambda n, b: b["rider"] and b["rider"]["online"])
    await until(seen, lambda n, b: b["rider"] and not b["rider"]["online"], OFFLINE_AFTER + 4)
    watching.cancel()


async def test_many_viewers_get_the_same_update(world):
    await world.actors()
    order = await world.order()
    logs = [[] for _ in range(30)]
    tasks = [asyncio.create_task(read_events(world, order, log)) for log in logs]
    await asyncio.gather(*(until(log, lambda n, b: n == "snapshot") for log in logs))
    await world.pay(order)
    await asyncio.gather(*(until(log, lambda n, b: n == "status" and b["status"] == "ACCEPTED") for log in logs))
    for task in tasks:
        task.cancel()
