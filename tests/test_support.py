"""Support answers with a scripted model, including one that lies."""

import json
from types import SimpleNamespace as NS

import httpx
import pytest

from app import cache
from app.config import get_settings
from app.db import pool
from app.support import assistant


@pytest.fixture
async def local(monkeypatch):
    """The app in this process, so that the model can be replaced."""
    from app.main import app

    monkeypatch.setattr(get_settings(), "anthropic_api_key", "test")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        yield client


def model(
    monkeypatch, *, answer="", status=None, eta=None, tools=("get_order_status", "get_delay_analysis"), order_id=None
):
    async def create(messages, **_):
        asked = messages[0]["content"].split()[3]
        if tools and len(messages) == 1:
            calls = [
                NS(type="tool_use", id=str(i), name=t, input={"order_id": order_id or asked})
                for i, t in enumerate(tools)
            ]
            return NS(stop_reason="tool_use", content=calls)
        body = {"answer": answer, "order_id": asked, "status": status, "eta_minutes": eta}
        return NS(stop_reason="end_turn", content=[NS(type="text", text=json.dumps(body))])

    monkeypatch.setattr(assistant, "client", lambda: NS(messages=NS(create=create)))


async def ask(client, world, order, question="Where is my order?"):
    r = await client.post("/api/support/ask", json={"question": question, "order_id": order["id"]},
                          headers={"Authorization": f"Bearer {world.customers[0]['token']}"})  # fmt: skip
    assert r.status_code == 200, r.text
    return r.json()


async def accepted(world):
    await world.actors()
    order = await world.order()
    await world.pay(order)
    return order


async def test_grounded_answer_is_kept(world, local, monkeypatch):
    order = await accepted(world)
    eta = round((await world.get(order))["eta_seconds"] / 60)
    model(monkeypatch, answer=f"The restaurant is cooking. About {eta} minutes to go.", status="ACCEPTED", eta=eta)
    body = await ask(local, world, order)
    assert body["answered_by"] == "claude" and body["status"] == "ACCEPTED"
    assert [s["tool"] for s in body["sources"]] == ["get_order_status", "get_delay_analysis"]


@pytest.mark.parametrize("lie", [
    dict(answer="It has been delivered!", status="DELIVERED"),
    dict(answer="It has been delivered!", status="ACCEPTED"),
    dict(answer="Your rider has picked up the food.", status="ACCEPTED"),
    dict(answer="It will arrive in 3 minutes.", status="ACCEPTED"),
    dict(answer="It arrives at 19:45.", status="ACCEPTED"),
    dict(answer="All good.", status="ACCEPTED", eta=2),
    dict(answer="It is being prepared.", status="ACCEPTED", tools=()),
])  # fmt: skip
async def test_invented_facts_never_reach_the_customer(world, local, monkeypatch, lie):
    order = await accepted(world)
    model(monkeypatch, **lie)
    body = await ask(local, world, order)
    assert body["answered_by"] == "rules" and body["status"] == "ACCEPTED"
    assert "preparing" in body["answer"] and "delivered" not in body["answer"]


async def test_model_cannot_read_other_customers_orders(world, local, monkeypatch):
    order = await accepted(world)
    await world.actors(restaurants=0)
    private = await world.order(customer=world.customers[1])
    model(monkeypatch, answer="It is placed.", status="PLACED", tools=("get_order_status",), order_id=private["id"])
    body = await ask(local, world, order)
    assert body["answered_by"] == "rules" and body["order_id"] == order["id"]
    r = await world.call(
        "POST", "/api/support/ask", world.customers[0], json={"question": "?", "order_id": private["id"]}
    )
    assert r.status_code == 404


async def test_delay_reasons(world, admin):
    await world.actors(riders=1)
    question = {"question": "Why is it late?"}

    async def reason(order):
        r = await world.call("POST", "/api/support/ask", world.customers[0], json={**question, "order_id": order["id"]})
        return r.json()["delay_reason"]

    order = await world.order()
    assert await reason(order) == "PAYMENT_PENDING"
    await world.pay(order)
    assert await reason(order) == "ON_TIME"
    await pool().execute(
        "UPDATE orders SET ready_due_at = now() - interval '9 min', promised_at = now() WHERE id=$1", order["id"]
    )
    assert await reason(order) == "KITCHEN_DELAY"
    ops = (await world.call("GET", "/api/ops/delays?limit=500", admin)).json()
    mine = next(d for d in ops["delayed"] if d["order_id"] == order["id"])
    assert mine["is_late"] and mine["evidence"]["kitchen_over_plan_seconds"] >= 540
    await cache.redis().flushdb()  # no riders at all
    waiting = await world.ready()
    await pool().execute("UPDATE orders SET ready_at = now() - interval '5 min' WHERE id=$1", waiting["id"])
    assert await reason(waiting) == "NO_RIDER_AVAILABLE"
    rider = world.riders[0]
    await world.ping(rider)
    await world.accept(rider, await world.wait_offer(rider, order_id=waiting["id"]))
    await cache.redis().delete(f"rider:{rider['id']}")
    assert await reason(waiting) == "RIDER_OFFLINE"
