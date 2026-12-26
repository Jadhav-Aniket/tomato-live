import math
import random

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.config import get_settings
from app.db import pool
from app.errors import ApiError
from app.geo import store
from app.ids import new_id
from app.ratelimit import per_ip
from app.schemas import Point
from app.security import issue_token

router = APIRouter(prefix="/api/eval", tags=["eval"])
MENU = [("Paneer Biryani", 249), ("Masala Dosa", 120), ("Butter Naan", 45), ("Mango Lassi", 90)]


class ActorsBody(BaseModel):
    riders: int = Field(0, ge=0, le=2000)
    restaurants: int = Field(0, ge=0, le=500)
    customers: int = Field(0, ge=0, le=2000)
    near: Point = Point(lat=12.9716, lng=77.5946)
    rider_capacity: int = Field(2, ge=1, le=10)


def scatter(near: Point, max_m: float) -> tuple[float, float]:
    metres, angle = max_m * math.sqrt(random.random()), random.random() * 2 * math.pi
    lat = near.lat + metres * math.cos(angle) / 111_320
    return lat, near.lng + metres * math.sin(angle) / (111_320 * math.cos(math.radians(near.lat)))


@router.post("/actors", dependencies=[per_ip("eval-actors", 60, 60)])
async def create_actors(body: ActorsBody) -> dict:
    """Test users with tokens, scattered around `near`. Returns 404 unless EVAL_MODE is on. Never creates admins."""
    if not get_settings().eval_mode:
        raise ApiError(404, "NOT_FOUND", "Not Found")
    riders = [(new_id("rid"), *scatter(body.near, 2000)) for _ in range(body.riders)]
    restaurants = [(new_id("res"), *scatter(body.near, 1500)) for _ in range(body.restaurants)]
    customers = [(new_id("cus"), *scatter(body.near, 3000)) for _ in range(body.customers)]
    users = [
        (i, role, f"Eval {role} {n + 1}", lat, lng)
        for role, group in (("rider", riders), ("restaurant", restaurants), ("customer", customers))
        for n, (i, lat, lng) in enumerate(group)
    ]
    async with pool().acquire() as conn, conn.transaction():
        await conn.executemany("INSERT INTO users (id, role, name, home_lat, home_lng) VALUES ($1,$2,$3,$4,$5)", users)
        await conn.executemany(
            "INSERT INTO riders (id, capacity) VALUES ($1,$2)", [(i, body.rider_capacity) for i, _, _ in riders]
        )
        await conn.executemany("INSERT INTO restaurants (id, lat, lng) VALUES ($1,$2,$3)", restaurants)
        await conn.executemany(
            "INSERT INTO menu_items (id, restaurant_id, name, price) VALUES ($1,$2,$3,$4)",
            [(new_id("itm"), i, name, price) for i, _, _ in restaurants for name, price in MENU],
        )
    if riders:
        # Only a starting point: a rider who has really pinged is always preferred over these.
        await store.seed_provisional(riders)

    def out(group, role, **extra):
        return [
            {"id": i, "token": issue_token(i, role), "location": {"lat": lat, "lng": lng}, **extra}
            for i, lat, lng in group
        ]

    return {
        "riders": out(riders, "rider", capacity=body.rider_capacity),
        "restaurants": out(restaurants, "restaurant"),
        "customers": out(customers, "customer"),
    }
