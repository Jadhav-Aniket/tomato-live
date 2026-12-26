"""Black-box tests: a real API process and real workers against real Postgres and Redis.

Each pytest-xdist worker gets its own database, Redis db and port, so files can run in parallel."""

import asyncio
import os
import random
import subprocess
import sys
import time
import uuid

SLOT = int(os.environ.get("PYTEST_XDIST_WORKER", "gw0").removeprefix("gw"))
PG = os.environ.get("TEST_PG", "postgresql://tomato:tomato@localhost:55432")
REDIS = os.environ.get("TEST_REDIS", "redis://localhost:56379")
DB = f"tomato_test_{SLOT}"
PORT = 8100 + SLOT
BASE = f"http://127.0.0.1:{PORT}"
OFFER_TTL = 2.0
OFFLINE_AFTER = 8.0

os.environ.update(
    DATABASE_URL=f"{PG}/{DB}", REDIS_URL=f"{REDIS}/{SLOT + 1}", JWT_SECRET="test-secret-" + "x" * 40,
    PAYMENT_WEBHOOK_SECRET="whsec_aiopen_r2_test", EVAL_MODE="true", PORT=str(PORT), ANTHROPIC_API_KEY="",
    ADMIN_EMAIL="admin@example.com", ADMIN_PASSWORD="admin-password-1",
    OFFER_TTL_SECONDS=str(OFFER_TTL), RIDER_OFFLINE_SECONDS=str(OFFLINE_AFTER), RIDER_STALE_SECONDS="3", DB_POOL_SIZE="8",
)  # fmt: skip

import asyncpg  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402

from app import cache, db  # noqa: E402
from app.payments.signature import sign  # noqa: E402

WORKERS = 1  # test_races.py adds more


@pytest.fixture(scope="session", autouse=True)
async def stack():
    admin = await asyncpg.connect(f"{PG}/postgres")
    await admin.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
    await admin.execute(f"CREATE DATABASE {DB}")
    await admin.close()
    await cache.redis().flushdb()
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
    procs = [subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(PORT),
                               "--log-level", "warning"])]  # fmt: skip
    procs += [subprocess.Popen([sys.executable, "-m", "app.dispatch.worker"]) for _ in range(WORKERS)]
    try:
        async with httpx.AsyncClient() as client:
            for _ in range(300):
                if any(p.poll() is not None for p in procs):
                    raise RuntimeError("a server process died at startup")
                try:
                    if (await client.get(f"{BASE}/healthz")).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.1)
            else:
                raise RuntimeError("API did not start")
        await db.connect()
        yield
    finally:
        for proc in procs:
            proc.terminate()
        for proc in procs:
            proc.wait(15)
        await db.close()
        await cache.close()


@pytest.fixture(scope="session")
async def http(stack):
    limits = httpx.Limits(max_connections=200)
    async with httpx.AsyncClient(base_url=BASE, timeout=20, limits=limits) as client:
        yield client


class World:
    """A patch of the map far from every other test, with helpers for the public API."""

    def __init__(self, http: httpx.AsyncClient):
        self.http = http
        self.lat, self.lng = random.uniform(-60, 60), random.uniform(-170, 170)
        self.riders, self.restaurants, self.customers = [], [], []

    async def actors(self, riders=0, restaurants=1, customers=1, capacity=2, away=0.0):
        r = await self.http.post("/api/eval/actors", json={
            "riders": riders, "restaurants": restaurants, "customers": customers,
            "near": {"lat": self.lat + away, "lng": self.lng}, "rider_capacity": capacity})  # fmt: skip
        assert r.status_code == 200, r.text
        body = r.json()
        self.riders += body["riders"]
        self.restaurants += body["restaurants"]
        self.customers += body["customers"]
        return self

    async def call(self, method, path, actor=None, **kw):
        headers = kw.pop("headers", {})
        if actor:
            headers["Authorization"] = f"Bearer {actor['token']}"
        return await self.http.request(method, path, headers=headers, **kw)

    async def order(self, key=None, dropoff=None, customer=None, restaurant=None):
        r = await self.call("POST", "/api/orders", customer or self.customers[0], json={
            "restaurant_id": (restaurant or self.restaurants[0])["id"],
            "items": [{"name": "Soup", "quantity": 2, "price": 99.5}],
            "dropoff": dropoff or {"lat": self.lat + 0.01, "lng": self.lng}},
            headers={"Idempotency-Key": key or uuid.uuid4().hex})  # fmt: skip
        assert r.status_code == 201, r.text
        return r.json()

    async def pay(self, order, event_id=None, amount=None, **kw):
        import json

        raw = json.dumps({"id": event_id or uuid.uuid4().hex, "type": "payment.succeeded",
                          "data": {"order_id": order["id"], "amount": amount or order["total"]}}).encode()  # fmt: skip
        header = sign(raw, **kw)
        return await self.http.post("/api/payments/webhook", content=raw, headers={"X-Signature": header})

    async def status(self, order, actor, status):
        return await self.call("POST", f"/api/orders/{order['id']}/status", actor, json={"status": status})

    async def ready(self, **kw):
        order = await self.order(**kw)
        assert (await self.pay(order)).status_code == 200
        owner = next(r for r in self.restaurants if r["id"] == order["restaurant_id"])
        r = await self.status(order, owner, "READY")
        assert r.status_code == 200, r.text
        return order

    async def ping(self, rider, lat=None, lng=None):
        r = await self.call("POST", f"/api/riders/{rider['id']}/location", rider,
                            json={"lat": self.lat if lat is None else lat, "lng": self.lng if lng is None else lng})  # fmt: skip
        assert r.status_code == 200, r.text

    async def offers(self, rider):
        r = await self.call("GET", f"/api/riders/{rider['id']}/offers", rider)
        assert r.status_code == 200, r.text
        return r.json()["offers"]

    async def wait_offer(self, rider, timeout=6.0, order_id=None):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            for offer in await self.offers(rider):
                if order_id in (None, offer["order_id"]):
                    return offer
            await asyncio.sleep(0.05)
        state = {
            "jobs": await db.pool().fetch("SELECT *, now() - run_at AS overdue FROM dispatch_jobs"),
            "offers": await db.pool().fetch(
                "SELECT *, now() - created_at AS age FROM offers WHERE rider_id=$1", rider["id"]
            ),
            "rider": await db.pool().fetchrow("SELECT * FROM riders WHERE id=$1", rider["id"]),
            "seen": await cache.redis().zrange("riders:seen", 0, -1, withscores=True),
            "time": await cache.redis().time(),
        }
        raise AssertionError(f"no offer arrived for {rider['id']} order={order_id}: {state}")

    async def accept(self, rider, offer):
        return await self.call("POST", f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept", rider)

    async def get(self, order, actor=None):
        r = await self.call("GET", f"/api/orders/{order['id']}", actor or self.customers[0])
        assert r.status_code == 200, r.text
        return r.json()

    @property
    def restaurant_at(self):
        return self.restaurants[0]["location"]


@pytest.fixture
async def world(http):
    return World(http)


@pytest.fixture(scope="session")
async def admin(http):
    r = await http.post("/api/auth/login", json={"email": "admin@example.com", "password": "admin-password-1"})
    return r.json()
