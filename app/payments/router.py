import hashlib
import json
from decimal import Decimal
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, Field, ValidationError

from app import events
from app.config import get_settings
from app.db import pool
from app.errors import ApiError
from app.ids import new_id
from app.orders.access import forbidden, not_found
from app.orders.service import add_event, apply
from app.payments import signature
from app.security import Principal, require

router = APIRouter(prefix="/api", tags=["payments"])


class PaymentData(BaseModel):
    order_id: str = Field(min_length=1, max_length=80)
    amount: Decimal = Field(gt=0, allow_inf_nan=False)


class PaymentEvent(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    type: str = Field(min_length=1, max_length=100)
    data: dict[str, Any]


@router.post(
    "/payments/webhook",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": PaymentEvent.model_json_schema(),
                    "example": {
                        "id": "evt_1",
                        "type": "payment.succeeded",
                        "data": {"order_id": "ord_...", "amount": 498},
                    },
                }
            },
        }
    },
)
async def webhook(request: Request, x_signature: Annotated[str | None, Header()] = None) -> dict:
    """`X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`

    A repeated event id has no second effect and returns `duplicate: true`."""
    raw = await request.body()
    signature.verify(x_signature, raw)  # before parsing: unsigned bytes are not trusted at all
    try:
        event = PaymentEvent.model_validate_json(raw)
        payment = PaymentData.model_validate(event.data) if event.type == "payment.succeeded" else None
    except ValidationError as exc:
        raise ApiError(
            422,
            "VALIDATION_ERROR",
            "The event is not valid.",
            [{"field": ".".join(map(str, e["loc"])), "message": e["msg"]} for e in exc.errors()],
        ) from None

    payload = json.dumps([event.type, event.data], sort_keys=True)
    payload_hash = hashlib.sha256(payload.encode()).hexdigest()
    order_id = payment.order_id if payment else None
    async with pool().acquire() as conn, conn.transaction():
        # A parallel copy of the same event waits here until the first one commits, then sees a conflict.
        fresh = await conn.fetchval(
            """INSERT INTO payment_events (id, type, order_id, payload_hash, result) VALUES ($1,$2,$3,$4,'ignored')
               ON CONFLICT (id) DO NOTHING RETURNING true""",
            event.id,
            event.type,
            order_id,
            payload_hash,
        )
        if not fresh:
            seen = await conn.fetchrow("SELECT payload_hash, result FROM payment_events WHERE id = $1", event.id)
            if seen["payload_hash"] != payload_hash:
                raise ApiError(409, "EVENT_ID_REUSED", "This event id was already used with different content.")
            return {"received": True, "duplicate": True, "result": seen["result"]}
        if payment is None:
            return {"received": True, "duplicate": False, "result": "ignored"}
        # Raising below rolls the event row back, so the provider can retry it.
        order = await conn.fetchrow("SELECT * FROM orders WHERE id = $1 FOR UPDATE", order_id)
        if order is None:
            raise not_found(order_id)
        if payment.amount != order["total"]:
            raise ApiError(
                422,
                "AMOUNT_MISMATCH",
                "The paid amount differs from the order total.",
                {"expected": float(order["total"]), "received": float(payment.amount)},
            )
        result = await _settle(conn, order, event.id)
        await conn.execute("UPDATE payment_events SET result = $2 WHERE id = $1", event.id, result)
    await events.order_changed(order_id)
    return {"received": True, "duplicate": False, "result": result}


async def _settle(conn, order, event_id: str) -> str:
    if order["payment_status"] != "PENDING":
        return "already_paid"
    data = {"event_id": event_id, "amount": float(order["total"])}
    if order["status"] == "CANCELLED":
        # The money arrived after cancellation: give it back, never revive the order.
        await conn.execute("UPDATE orders SET payment_status = 'REFUND_PENDING' WHERE id = $1", order["id"])
        await add_event(conn, order["id"], "REFUND_PENDING", "system", None, data)
        return "refund_pending"
    await conn.execute("UPDATE orders SET payment_status = 'PAID' WHERE id = $1", order["id"])
    await add_event(conn, order["id"], "PAID", "system", None, data)
    if get_settings().auto_accept_on_payment:
        await apply(conn, order, "ACCEPTED", "system", None)
    return "paid"


@router.post("/orders/{order_id}/pay")
async def pay(order_id: str, user: Annotated[Principal, Depends(require("customer"))]) -> dict:
    """Mock provider: charges nothing and calls our own webhook over HTTP with a real signature."""
    order = await pool().fetchrow("SELECT customer_id, total, status FROM orders WHERE id = $1", order_id)
    if order is None:
        raise not_found(order_id)
    if order["customer_id"] != user.id:
        raise forbidden()
    if order["status"] == "CANCELLED":
        raise ApiError(409, "ORDER_CANCELLED", "A cancelled order cannot be paid.")
    event = {
        "id": new_id("evt"),
        "type": "payment.succeeded",
        "data": {"order_id": order_id, "amount": float(order["total"])},
    }
    raw = json.dumps(event).encode()
    headers = {"X-Signature": signature.sign(raw), "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            answer = await client.post(
                f"http://127.0.0.1:{get_settings().port}/api/payments/webhook", content=raw, headers=headers
            )
            answer.raise_for_status()
    except httpx.HTTPError:
        raise ApiError(502, "PAYMENT_PROVIDER_ERROR", "The payment could not be confirmed. Try again.") from None
    return {"event_id": event["id"], **answer.json()}
