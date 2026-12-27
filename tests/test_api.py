"""Auth, validation, errors, state machine, idempotency and payments."""

import asyncio
import time
import uuid

import pytest

from app.db import pool


def is_error(r, status, code):
    assert r.status_code == status, r.text
    assert set(r.json()) == {"error"}
    assert set(r.json()["error"]) == {"code", "message", "details", "request_id"}
    assert r.json()["error"]["code"] == code, r.text


async def test_one_error_shape_everywhere(world):
    await world.actors()
    customer = world.customers[0]
    is_error(await world.call("GET", "/nope"), 404, "NOT_FOUND")
    is_error(await world.call("GET", "/api/orders/x"), 401, "UNAUTHENTICATED")
    is_error(await world.call("GET", "/api/orders/x", {"token": "bad"}), 401, "UNAUTHENTICATED")
    is_error(await world.call("GET", "/api/orders/x", customer), 404, "ORDER_NOT_FOUND")
    is_error(await world.call("GET", "/api/ops/delays", customer), 403, "FORBIDDEN")
    bad = {"restaurant_id": world.restaurants[0]["id"], "items": []}
    headers = {"Idempotency-Key": "k"}
    is_error(await world.call("POST", "/api/orders", customer, json=bad, headers=headers), 422, "VALIDATION_ERROR")
    is_error(await world.call("POST", "/api/orders", customer, content=b"{", headers=headers), 422, "VALIDATION_ERROR")
    good = {"restaurant_id": world.restaurants[0]["id"], "items": [{"name": "Soup", "price": 5}]}
    is_error(await world.call("POST", "/api/orders", customer, json=good), 400, "IDEMPOTENCY_KEY_REQUIRED")
    is_error(
        await world.call("POST", "/api/orders", world.restaurants[0], json=good, headers=headers), 403, "FORBIDDEN"
    )
    assert (await world.call("GET", "/docs")).status_code == 200
    assert "/api/orders/{order_id}/track" in (await world.call("GET", "/openapi.json")).json()["paths"]


async def test_register_and_login(http):
    email = f"{uuid.uuid4().hex}@example.com"
    body = {"role": "rider", "name": "Asha", "email": email, "password": "long-enough", "capacity": 3}
    r = await http.post("/api/auth/register", json=body)
    assert r.status_code == 201 and r.json()["role"] == "rider"
    is_error(await http.post("/api/auth/register", json=body), 409, "EMAIL_TAKEN")
    is_error(await http.post("/api/auth/register", json={**body, "role": "admin"}), 422, "VALIDATION_ERROR")
    assert (
        await http.post("/api/auth/login", json={"email": email.upper(), "password": "long-enough"})
    ).status_code == 200
    is_error(await http.post("/api/auth/login", json={"email": email, "password": "wrong"}), 401, "BAD_CREDENTIALS")


async def test_people_cannot_touch_each_others_things(world):
    await world.actors(riders=2, customers=2, restaurants=2)
    order = await world.order()
    path = f"/api/orders/{order['id']}"
    for outsider in (world.customers[1], world.restaurants[1], world.riders[0]):
        is_error(await world.call("GET", path, outsider), 403, "FORBIDDEN")
        is_error(await world.call("GET", path + "/track", outsider), 403, "FORBIDDEN")
        is_error(await world.status(order, outsider, "CANCELLED"), 403, "FORBIDDEN")
    a, b = world.riders
    is_error(
        await world.call("POST", f"/api/riders/{b['id']}/location", a, json={"lat": 1, "lng": 1}), 403, "FORBIDDEN"
    )
    is_error(await world.call("GET", f"/api/riders/{b['id']}/offers", a), 403, "FORBIDDEN")


async def test_full_journey(world):
    await world.actors(riders=1)
    rider, kitchen = world.riders[0], world.restaurants[0]
    order = await world.order()
    assert (order["status"], order["total"]) == ("PLACED", 199.0)
    await world.pay(order)
    assert (await world.get(order))["status"] == "ACCEPTED"
    assert (await world.status(order, kitchen, "ACCEPTED")).status_code == 200  # retry is harmless
    await world.ping(rider)
    await world.status(order, kitchen, "READY")
    offer = await world.wait_offer(rider)
    assert offer["order_id"] == order["id"]
    is_error(await world.status(order, rider, "PICKED_UP"), 403, "NOT_ASSIGNED")
    assert (await world.accept(rider, offer)).status_code == 200
    assert (await world.accept(rider, offer)).status_code == 200  # retry is harmless
    assert (await world.get(order))["rider"]["id"] == rider["id"]
    is_error(await world.status(order, rider, "DELIVERED"), 409, "ILLEGAL_TRANSITION")
    for status in ("PICKED_UP", "DELIVERED", "DELIVERED"):
        r = await world.status(order, rider, status)
        assert r.status_code == 200 and r.json()["status"] == status
    assert await pool().fetchval("SELECT load FROM riders WHERE id=$1", rider["id"]) == 0


LEGAL = {("PLACED", "ACCEPTED"), ("ACCEPTED", "READY"), ("READY", "PICKED_UP"), ("PICKED_UP", "DELIVERED"),
         ("PLACED", "CANCELLED"), ("ACCEPTED", "CANCELLED"), ("READY", "CANCELLED")}  # fmt: skip
STATES = ["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


@pytest.mark.parametrize("current", STATES)
async def test_every_transition(world, admin, current):
    """Every (from, to) pair as admin, who may make any legal move."""
    await world.actors(riders=1, capacity=10)
    rider = world.riders[0]["id"]
    for target in STATES:
        order = await world.order()
        await pool().execute("UPDATE riders SET load = load + 1 WHERE id=$1", rider)
        await pool().execute("UPDATE orders SET payment_status='PAID', status=$2, rider_id=$3 WHERE id=$1",
                             order["id"], current, rider)  # fmt: skip
        r = await world.status(order, admin, target)
        after = (await world.get(order))["status"]
        if (current, target) in LEGAL:
            assert r.status_code == 200 and after == target, (current, target, r.text)
        elif current == target and current != "PLACED":
            assert r.status_code == 200 and after == current
        else:
            is_error(r, 409, "ILLEGAL_TRANSITION")
            assert after == current


async def test_roles_and_cancellation(world):
    await world.actors()
    customer, kitchen = world.customers[0], world.restaurants[0]
    order = await world.order()
    is_error(await world.status(order, customer, "ACCEPTED"), 403, "FORBIDDEN")
    is_error(await world.status(order, kitchen, "ACCEPTED"), 409, "PAYMENT_REQUIRED")
    is_error(await world.status(order, kitchen, "DELIVERED"), 403, "FORBIDDEN")
    assert (await world.status(order, customer, "CANCELLED")).json()["payment_status"] == "PENDING"
    assert (await world.pay(order)).json()["result"] == "refund_pending"  # paid too late: never revived
    assert (await world.get(order))["status"] == "CANCELLED"
    cooked = await world.ready()
    is_error(await world.status(cooked, customer, "CANCELLED"), 409, "ILLEGAL_TRANSITION")
    assert (await world.status(cooked, kitchen, "CANCELLED")).json()["payment_status"] == "REFUND_PENDING"


async def test_parallel_creates_with_one_key_make_one_order(world):
    await world.actors(customers=2)
    body = {"restaurant_id": world.restaurants[0]["id"], "items": [{"name": "Masala Dosa", "qty": 1}]}
    headers = {"Idempotency-Key": "same"}
    send = lambda who, b: world.call("POST", "/api/orders", who, json=b, headers=dict(headers))  # noqa: E731
    replies = await asyncio.gather(*(send(world.customers[0], body) for _ in range(30)))
    assert sorted({r.status_code for r in replies}) == [200, 201]
    assert sum(r.status_code == 201 for r in replies) == 1
    assert len({r.json()["id"] for r in replies}) == 1
    is_error(await send(world.customers[0], {**body, "address": "elsewhere"}), 409, "IDEMPOTENCY_KEY_REUSED")
    other = await send(world.customers[1], body)  # keys belong to one customer
    assert other.status_code == 201 and other.json()["id"] != replies[0].json()["id"]


async def test_webhook_rejects_forgeries_and_old_replays(world, http):
    await world.actors()
    order = await world.order()
    url = "/api/payments/webhook"
    is_error(await world.pay(order, timestamp=int(time.time()) - 301), 401, "SIGNATURE_EXPIRED")
    is_error(await world.pay(order, timestamp=int(time.time()) + 400), 401, "SIGNATURE_EXPIRED")
    now = int(time.time())
    for header in (f"t={now},v1={'0' * 64}", f"t={now}", "junk", f"t=é,v1={'0' * 64}".encode(), f"t=,v1={'0' * 64}"):
        is_error(await http.post(url, content=b"{}", headers={"X-Signature": header}), 401, "SIGNATURE_INVALID")
    is_error(await http.post(url, content=b"{}"), 401, "SIGNATURE_MISSING")
    is_error(await world.pay(order, amount=1), 422, "AMOUNT_MISMATCH")
    is_error(await world.pay({"id": "ord_missing", "total": 5}), 404, "ORDER_NOT_FOUND")
    assert (await world.get(order))["payment_status"] == "PENDING"


async def test_webhook_is_idempotent_in_parallel(world):
    await world.actors()
    order = await world.order()
    event = uuid.uuid4().hex
    replies = await asyncio.gather(*(world.pay(order, event_id=event) for _ in range(20)))
    assert all(r.status_code == 200 for r in replies)
    assert sum(not r.json()["duplicate"] for r in replies) == 1
    is_error(await world.pay(order, event_id=event, amount=7), 409, "EVENT_ID_REUSED")
    assert (await world.pay(order)).json()["result"] == "already_paid"
    paid = await pool().fetchval("SELECT count(*) FROM order_events WHERE order_id=$1 AND type='PAID'", order["id"])
    assert paid == 1


async def test_mock_provider_pays_through_the_signed_webhook(world):
    await world.actors()
    order = await world.order()
    r = await world.call("POST", f"/api/orders/{order['id']}/pay", world.customers[0])
    assert r.status_code == 200 and r.json()["result"] == "paid"
    assert (await world.get(order))["status"] == "ACCEPTED"


async def test_rate_limit(world):
    await world.actors()
    replies = [
        await world.call("POST", "/api/support/ask", world.customers[0], json={"question": "hi"}) for _ in range(25)
    ]
    limited = [r for r in replies if r.status_code == 429]
    assert limited and replies[0].status_code == 200
    is_error(limited[0], 429, "RATE_LIMITED")
    assert int(limited[0].headers["Retry-After"]) >= 1


async def test_demo_logins_from_the_readme(world):
    who = {}
    for role in ("customer", "restaurant", "rider", "admin"):
        r = await world.call("POST", "/api/auth/login", json={
            "email": f"{role}@demo.tomato.example", "password": "tomato-demo-2026"})  # fmt: skip
        assert r.status_code == 200 and r.json()["role"] == role
        who[role] = r.json()
    body = {"restaurant_id": who["restaurant"]["id"], "items": [{"name": "Masala Dosa", "quantity": 2}]}
    r = await world.call(
        "POST", "/api/orders", who["customer"], json=body, headers={"Idempotency-Key": uuid.uuid4().hex}
    )
    assert r.status_code == 201 and r.json()["total"] == 240
    assert (await world.call("GET", "/api/ops/delays", who["admin"])).status_code == 200
