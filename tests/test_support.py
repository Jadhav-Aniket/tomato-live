"""Support answers with a scripted model, including one that lies."""

import json

import httpx
import pytest

from app import cache
from app.config import get_settings
from app.db import pool
from app.support import assistant, grounding


@pytest.fixture
async def local(monkeypatch):
    """The app in this process, so that the model can be replaced."""
    from app.main import app

    monkeypatch.setattr(get_settings(), "llm_api_key", "test")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        yield client


def model(
    monkeypatch, *, answer="", status=None, eta=None, tools=("get_order_status", "get_delay_analysis"), order_id=None
):
    """A provider that speaks the real wire format but says whatever the test wants."""
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        asked = body["messages"][1]["content"].split()[3]
        if tools and len(requests) == 1:
            calls = [(t, {"order_id": order_id or asked}) for t in tools]
        else:
            calls = [("reply", {"answer": answer, "order_id": asked, "status": status, "eta_minutes": eta})]
        made = [
            {"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
            for i, (n, a) in enumerate(calls)
        ]
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "tool_calls": made}}]})

    provider(monkeypatch, respond)
    return requests


def provider(monkeypatch, respond):
    fake = httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://llm/")
    monkeypatch.setattr(assistant, "client", lambda: fake)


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
    requests = model(
        monkeypatch, answer=f"The restaurant is cooking. About {eta} minutes to go.", status="ACCEPTED", eta=eta
    )
    body = await ask(local, world, order)
    assert body["answered_by"] == "ai" and body["status"] == "ACCEPTED"
    assert [s["tool"] for s in body["sources"]] == ["get_order_status", "get_delay_analysis"]
    # The second request carries both tool results, matched to their calls.
    assert [m.get("tool_call_id") for m in requests[1]["messages"][-2:]] == ["c0", "c1"]


@pytest.mark.parametrize("reply", [
    httpx.Response(429, json={"error": "slow down"}),
    httpx.Response(200, json={"choices": [{"message": {"content": "It is delivered."}}]}),
    httpx.Response(200, json={"choices": []}),
    httpx.Response(200, text="oops"),
    httpx.Response(200, json={"choices": [{"message": {"tool_calls": [
        {"id": "1", "function": {"name": "get_order_status", "arguments": "{broken"}}]}}]}),
])  # fmt: skip
async def test_broken_or_rate_limited_provider_still_gets_an_answer(world, local, monkeypatch, reply):
    order = await accepted(world)
    provider(monkeypatch, lambda _: reply)
    body = await ask(local, world, order)
    assert body["answered_by"] == "rules" and "preparing" in body["answer"]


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


@pytest.mark.parametrize("status, text, fine", [
    ("READY", "Your order is currently being prepared.", False),
    ("READY", "Your food is ready and a rider is coming to collect it.", True),
    ("ACCEPTED", "The restaurant is preparing your food.", True),
    ("ACCEPTED", "Your food is ready.", False),
    ("ACCEPTED", "A rider will come once it is ready.", True),
    ("PLACED", "The restaurant is still cooking.", False),
    ("PICKED_UP", "Your rider is on the way to you.", True),
    ("READY", "Your order is on its way to you.", False),
    ("PICKED_UP", "It has not been delivered yet.", True),
])  # fmt: skip
def test_wording_must_match_the_stage(status, text, fine):
    data = {"status": status, "eta_minutes": 14}
    assert (grounding.problem(text, status, 14, data, [data]) is None) is fine
