from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Response

from app.db import pool
from app.errors import ApiError
from app.orders import service, view
from app.orders.access import can_see, forbidden, not_found
from app.orders.schemas import ChangeStatus, CreateOrder, OrderOut
from app.ratelimit import per_user
from app.security import CurrentUser, Principal, require

router = APIRouter(prefix="/api", tags=["orders"])


async def _read(order_id: str) -> dict:
    async with pool().acquire() as conn:
        return (await view.load(conn, order_id)).order_json()


@router.post(
    "/orders",
    status_code=201,
    response_model=OrderOut,
    dependencies=[per_user("orders", 300, 600)],
    responses={200: {"description": "Replay of an earlier request with the same key", "model": OrderOut}},
)
async def create_order(
    body: CreateOrder,
    response: Response,
    user: Annotated[Principal, Depends(require("customer"))],
    idempotency_key: Annotated[str | None, Header(max_length=200, description="Required")] = None,
):
    if not idempotency_key or not idempotency_key.strip():
        raise ApiError(400, "IDEMPOTENCY_KEY_REQUIRED", "Send an Idempotency-Key header.")
    order_id, created = await service.create(user, idempotency_key.strip(), body)
    if not created:
        response.status_code = 200
        response.headers["Idempotency-Replayed"] = "true"
    return await _read(order_id)


@router.get("/orders", response_model=list[OrderOut])
async def list_orders(user: CurrentUser, limit: Annotated[int, Query(ge=1, le=100)] = 20):
    """Your own orders, newest first. Admins see all."""
    column = {"customer": "customer_id", "restaurant": "restaurant_id", "rider": "rider_id"}.get(user.role)
    where, args = (f"WHERE {column} = $2", [user.id]) if column else ("", [])
    async with pool().acquire() as conn:
        rows = await conn.fetch(f"SELECT id FROM orders {where} ORDER BY placed_at DESC LIMIT $1", limit, *args)
        return [v.order_json() for v in await view.load_many(conn, [r["id"] for r in rows])]


@router.get("/orders/{order_id}", response_model=OrderOut)
async def get_order(order_id: str, user: CurrentUser):
    async with pool().acquire() as conn:
        found = await view.load(conn, order_id)
        if found is None:
            raise not_found(order_id)
        if not await can_see(conn, user, found.row):
            raise forbidden()
        return found.order_json()


@router.post("/orders/{order_id}/status", response_model=OrderOut)
async def change_status(order_id: str, body: ChangeStatus, user: CurrentUser):
    """PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED, or CANCELLED before pickup.

    Restaurants set ACCEPTED and READY, the assigned rider sets PICKED_UP and DELIVERED.
    Repeating the current status succeeds without doing anything."""
    await service.change_status(user, order_id, body.status, body.reason)
    return await _read(order_id)


@router.get("/restaurants/{restaurant_id}/menu")
async def menu(restaurant_id: str) -> dict:
    rows = await pool().fetch(
        "SELECT id, name, price FROM menu_items WHERE restaurant_id = $1 ORDER BY name", restaurant_id
    )
    return {"items": [{"id": r["id"], "name": r["name"], "price": float(r["price"])} for r in rows]}
