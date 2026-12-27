"""City simulator (G2). Uses only the public API and exits 1 if any guarantee is broken.

uv run python scripts/simulate.py                                       # 200 orders, 100 riders, local
uv run python scripts/simulate.py --base-url https://... --orders 300 --duration 120
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import math
import random
import statistics
import sys
import time
import uuid
from collections import Counter, defaultdict

import httpx


def percentile(values: list[float], p: float) -> float:
    return statistics.quantiles(values, n=100)[int(p) - 1] if len(values) > 1 else (values or [0])[0]


class Simulation:
    def __init__(self, args, http: httpx.AsyncClient):
        self.args, self.http = args, http
        self.accepted_by: dict[str, set[str]] = defaultdict(set)
        self.carrying: dict[str, set[str]] = defaultdict(set)
        self.ready_at: dict[str, float] = {}
        self.offered_after: dict[str, float] = {}
        self.orders: dict[str, dict] = {}
        self.delivered: set[str] = set()
        self.problems: list[str] = []
        self.answers: Counter = Counter()
        self.latency: dict[str, list[float]] = defaultdict(list)
        self.trips: set[asyncio.Task] = set()
        self.stream_events: list[int] = []
        self.slow: Counter = Counter()
        self.drops: Counter = Counter()
        self.began = time.monotonic()

    async def call(self, label, method, path, actor=None, **kw) -> httpx.Response:
        headers = kw.pop("headers", {})
        if actor:
            headers["Authorization"] = f"Bearer {actor['token']}"
        for attempt in range(20):  # like a phone in a tunnel: keep trying, every request here is safe to repeat
            started = time.monotonic()
            try:
                r = await self.http.request(method, path, headers=headers, **kw)
                break
            except httpx.TransportError as exc:
                self.answers[f"{label} {type(exc).__name__}"] += 1
                self.drops[int(time.monotonic() - self.began)] += 1
                if attempt == 19:
                    raise
                await asyncio.sleep(0.5)
        took = time.monotonic() - started
        self.latency[label].append(took)
        if took > 1:
            self.slow[int(started - self.began)] += 1
        self.answers[f"{label} {r.status_code}"] += 1
        if r.status_code >= 500:
            self.problems.append(f"{label} returned {r.status_code}: {r.text[:200]}")
        return r

    async def run(self) -> bool:
        a = self.args
        r = await self.call("actors", "POST", "/api/eval/actors", json={
            "riders": a.riders, "restaurants": 10, "customers": 50,
            "near": {"lat": a.lat, "lng": a.lng}, "rider_capacity": a.capacity})  # fmt: skip
        r.raise_for_status()
        actors = r.json()
        self.riders, self.restaurants, self.customers = actors["riders"], actors["restaurants"], actors["customers"]
        riding = [asyncio.create_task(self.ride(rider)) for rider in self.riders]
        started = time.monotonic()
        await asyncio.gather(*(self.place(i) for i in range(a.orders)))
        deadline = started + a.duration + a.grace
        while len(self.delivered) < len(self.orders) and time.monotonic() < deadline:
            if any(t.done() for t in riding):
                break
            await asyncio.sleep(0.2)
        took = time.monotonic() - started
        for task in riding:
            task.cancel()
        for result in await asyncio.gather(*riding, return_exceptions=True):
            if isinstance(result, Exception):
                self.problems.append(f"rider loop crashed: {result!r}")
        return await self.report(took)

    async def place(self, i: int) -> None:
        a = self.args
        await asyncio.sleep(i * a.duration / a.orders)
        customer, kitchen = random.choice(self.customers), random.choice(self.restaurants)
        body = {"restaurant_id": kitchen["id"], "items": [{"name": "Thali", "quantity": 1, "price": 180}]}
        key = {"Idempotency-Key": uuid.uuid4().hex}
        # Every tenth order is submitted twice at once, like an impatient double tap.
        taps = 2 if i % 10 == 0 else 1
        replies = await asyncio.gather(*(
            self.call("create", "POST", "/api/orders", customer, json=body, headers=dict(key)) for _ in range(taps)))  # fmt: skip
        if any(r.status_code not in (200, 201) for r in replies):
            self.problems.append(f"order {i} was not created: {replies[0].text[:200]}")
            return
        if len({r.json()["id"] for r in replies}) != 1:
            self.problems.append(f"order {i} was duplicated")
        order = replies[0].json()
        self.orders[order["id"]] = order
        if i % 20 == 0:
            task = asyncio.create_task(self.watch(order["id"], customer))
            self.trips.add(task)
        raw = json.dumps({"id": f"evt_{uuid.uuid4().hex}", "type": "payment.succeeded",
                          "data": {"order_id": order["id"], "amount": order["total"]}}).encode()  # fmt: skip
        t = str(int(time.time()))
        mac = hmac.new(a.webhook_secret.encode(), t.encode() + b"." + raw, hashlib.sha256).hexdigest()
        await self.call("webhook", "POST", "/api/payments/webhook", content=raw,
                        headers={"X-Signature": f"t={t},v1={mac}", "Content-Type": "application/json"})  # fmt: skip
        r = await self.call("ready", "POST", f"/api/orders/{order['id']}/status", kitchen, json={"status": "READY"})
        if r.status_code != 200:
            self.problems.append(f"order {order['id']} could not become READY: {r.text[:200]}")
        self.ready_at[order["id"]] = time.monotonic()

    async def watch(self, order_id: str, customer: dict) -> None:
        """One customer following the order over SSE."""
        events = 0
        last = None
        while last not in ("DELIVERED", "CANCELLED"):
            try:
                async with self.http.stream(
                    "GET", f"/api/orders/{order_id}/track", timeout=None,
                    headers={"Authorization": f"Bearer {customer['token']}"},
                ) as r:  # fmt: skip
                    if r.status_code != 200:
                        self.problems.append(f"tracking of {order_id} returned {r.status_code}")
                        return
                    async for line in r.aiter_lines():
                        if line.startswith("data: "):
                            events += 1
                            last = json.loads(line[6:])["status"]
            except httpx.TransportError:
                self.drops[int(time.monotonic() - self.began)] += 1
            await asyncio.sleep(0.5)  # a browser's EventSource reconnects by itself too
        self.stream_events.append(events)

    async def ride(self, rider: dict) -> None:
        angle, metres = random.random() * 2 * math.pi, 2000 * math.sqrt(random.random())
        lat = self.args.lat + metres * math.cos(angle) / 111_320
        lng = self.args.lng + metres * math.sin(angle) / (111_320 * math.cos(math.radians(self.args.lat)))
        await asyncio.sleep(random.random())
        next_ping = 0.0
        while True:
            if time.monotonic() >= next_ping:
                next_ping = time.monotonic() + 5
                lat, lng = lat + random.uniform(-3e-4, 3e-4), lng + random.uniform(-3e-4, 3e-4)
                await self.call(
                    "ping", "POST", f"/api/riders/{rider['id']}/location", rider, json={"lat": lat, "lng": lng}
                )
            r = await self.call("offers", "GET", f"/api/riders/{rider['id']}/offers", rider)
            if r.status_code == 200:
                for offer in r.json()["offers"]:
                    await self.take(rider, offer)
            await asyncio.sleep(self.args.poll)

    async def take(self, rider: dict, offer: dict) -> None:
        order_id = offer["order_id"]
        if order_id in self.ready_at:
            self.offered_after.setdefault(order_id, time.monotonic() - self.ready_at[order_id])
        path = f"/offers/{offer['offer_id']}/accept"
        thief = random.choice(self.riders)
        # The rider taps twice while somebody else tries to take the same offer.
        first, second, stolen = await asyncio.gather(
            self.call("accept", "POST", f"/api/riders/{rider['id']}{path}", rider),
            self.call("accept", "POST", f"/api/riders/{rider['id']}{path}", rider),
            self.call("steal", "POST", f"/api/riders/{thief['id']}{path}", thief))  # fmt: skip
        if stolen.status_code == 200 and thief is not rider:
            self.accepted_by[order_id].add(thief["id"])
        if 200 not in (first.status_code, second.status_code):
            return
        self.accepted_by[order_id].add(rider["id"])
        self.carrying[rider["id"]].add(order_id)
        if len(self.carrying[rider["id"]]) > rider["capacity"]:
            self.problems.append(f"rider {rider['id']} carries {len(self.carrying[rider['id']])} orders")
        task = asyncio.create_task(self.trip(rider, order_id))
        self.trips.add(task)

    async def trip(self, rider: dict, order_id: str) -> None:
        for status in ("PICKED_UP", "DELIVERED"):
            await asyncio.sleep(random.uniform(0.5, 1.5) * self.args.trip / 2)
            if status == "DELIVERED":  # before the request: the slot is free the moment the server commits
                self.carrying[rider["id"]].discard(order_id)
            r = await self.call("deliver", "POST", f"/api/orders/{order_id}/status", rider, json={"status": status})
            if r.status_code != 200:
                self.problems.append(f"{order_id} could not become {status}: {r.text[:200]}")
                return
        self.delivered.add(order_id)

    async def report(self, took: float) -> bool:
        if self.trips:
            _, stuck = await asyncio.wait(self.trips, timeout=15)
            for task in stuck:
                self.problems.append("a trip or tracking stream did not finish")
                task.cancel()
            for task in self.trips - stuck:
                if task.exception():
                    self.problems.append(f"task crashed: {task.exception()!r}")
        doubled = [o for o, riders in self.accepted_by.items() if len(riders) > 1]
        undelivered = set(self.orders) - self.delivered
        if len(self.orders) != self.args.orders:
            self.problems.append(f"only {len(self.orders)} of {self.args.orders} orders were created")
        waits = list(self.offered_after.values())
        print(f"\n{len(self.orders)} orders, {len(self.riders)} riders, finished in {took:.1f} s")
        print(f"  delivered            {len(self.delivered)}")
        print(f"  double assignments   {len(doubled)}")
        print(f"  not delivered        {len(undelivered)}")
        print(
            f"  READY to offer seen  p50 {percentile(waits, 50):.2f} s   p95 {percentile(waits, 95):.2f} s   max {max(waits or [0]):.2f} s"
        )
        print(
            f"  tracking streams     {len(self.stream_events)}, events per stream {min(self.stream_events or [0])}-{max(self.stream_events or [0])}"
        )
        print("  request latency (ms)      count    p50    p95")
        for label, values in sorted(self.latency.items()):
            print(
                f"    {label:<20} {len(values):>8} {percentile(values, 50) * 1000:>6.0f} {percentile(values, 95) * 1000:>6.0f}"
            )
        print("  answers              " + ", ".join(f"{k}: {v}" for k, v in sorted(self.answers.items())))
        if self.drops:
            print("  dropped connections  " + ", ".join(f"at {s} s: {n}" for s, n in sorted(self.drops.items())))
        if self.slow:
            print("  requests over 1 s    " + ", ".join(f"at {s} s: {n}" for s, n in sorted(self.slow.items())))
        for problem in self.problems[:20]:
            print(f"  PROBLEM {problem}")
        ok = not (doubled or undelivered or self.problems)
        print("PASS" if ok else "FAIL")
        return ok


async def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--base-url", default="http://localhost:8000")
    p.add_argument("--riders", type=int, default=100)
    p.add_argument("--orders", type=int, default=200)
    p.add_argument("--capacity", type=int, default=2)
    p.add_argument("--duration", type=float, default=40, help="seconds over which orders are placed")
    p.add_argument("--grace", type=float, default=60, help="extra seconds to finish deliveries")
    p.add_argument("--trip", type=float, default=8, help="average seconds from accept to delivery")
    p.add_argument("--poll", type=float, default=1, help="seconds between a rider's offer checks")
    p.add_argument("--lat", type=float, default=12.9716)
    p.add_argument("--lng", type=float, default=77.5946)
    p.add_argument("--webhook-secret", default="whsec_aiopen_r2_test")
    args = p.parse_args()
    limits = httpx.Limits(max_connections=300, max_keepalive_connections=300)
    async with httpx.AsyncClient(base_url=args.base_url, timeout=30, limits=limits) as http:
        return 0 if await Simulation(args, http).run() else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
