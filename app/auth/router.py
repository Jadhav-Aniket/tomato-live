from typing import Annotated, Literal

import asyncpg
from fastapi import APIRouter
from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.config import get_settings
from app.db import Conn, pool
from app.errors import ApiError
from app.ids import new_id
from app.ratelimit import per_ip, spend
from app.schemas import Point
from app.security import CurrentUser, hash_password, issue_token, verify_password

router = APIRouter(prefix="/api/auth", tags=["auth"])

Email = Annotated[
    str, StringConstraints(strip_whitespace=True, to_lower=True, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
]


class RegisterBody(BaseModel):
    role: Literal["customer", "restaurant", "rider"]
    name: str = Field(min_length=1, max_length=120)
    email: Email
    password: str = Field(min_length=8, max_length=128)
    location: Point | None = Field(None, description="Required for restaurants. A customer's default drop-off.")
    capacity: int = Field(2, ge=1, le=10, description="Riders only: orders carried at once")
    prep_minutes: int = Field(15, ge=1, le=180, description="Restaurants only")

    @model_validator(mode="after")
    def restaurant_needs_location(self):
        if self.role == "restaurant" and self.location is None:
            raise ValueError("location is required for restaurants")
        return self


class LoginBody(BaseModel):
    email: Email
    password: str = Field(max_length=128)


class Session(BaseModel):
    id: str
    role: str
    token: str


PREFIX = {"customer": "cus", "restaurant": "res", "rider": "rid", "admin": "adm"}


async def insert_user(conn: Conn, body: RegisterBody, password_hash: str) -> str:
    user_id = new_id(PREFIX[body.role])
    lat, lng = (body.location.lat, body.location.lng) if body.location else (None, None)
    await conn.execute(
        "INSERT INTO users (id, role, name, email, password_hash, home_lat, home_lng) VALUES ($1,$2,$3,$4,$5,$6,$7)",
        user_id,
        body.role,
        body.name,
        body.email,
        password_hash,
        lat,
        lng,
    )
    if body.role == "restaurant":
        await conn.execute(
            "INSERT INTO restaurants (id, lat, lng, prep_minutes) VALUES ($1,$2,$3,$4)",
            user_id,
            lat,
            lng,
            body.prep_minutes,
        )
    elif body.role == "rider":
        await conn.execute("INSERT INTO riders (id, capacity) VALUES ($1,$2)", user_id, body.capacity)
    return user_id


@router.post("/register", status_code=201, dependencies=[per_ip("register", 20, 20)])
async def register(body: RegisterBody) -> Session:
    password_hash = await hash_password(body.password)
    try:
        async with pool().acquire() as conn, conn.transaction():
            user_id = await insert_user(conn, body, password_hash)
    except asyncpg.UniqueViolationError:
        raise ApiError(409, "EMAIL_TAKEN", "An account with this email already exists.") from None
    return Session(id=user_id, role=body.role, token=issue_token(user_id, body.role))


@router.post("/login", dependencies=[per_ip("login-ip", 30, 30)])
async def login(body: LoginBody) -> Session:
    await spend("login-email", body.email, 10, 10)
    row = await pool().fetchrow("SELECT id, role, password_hash FROM users WHERE email = $1", body.email)
    if row is None or not row["password_hash"] or not await verify_password(row["password_hash"], body.password):
        raise ApiError(401, "BAD_CREDENTIALS", "The email or password is wrong.")
    return Session(id=row["id"], role=row["role"], token=issue_token(row["id"], row["role"]))


@router.get("/me")
async def me(user: CurrentUser) -> dict:
    row = await pool().fetchrow("SELECT id, role, name, email FROM users WHERE id = $1", user.id)
    if row is None:
        raise ApiError(404, "USER_NOT_FOUND", "This account no longer exists.")
    return dict(row)


async def ensure_admin() -> None:
    settings = get_settings()
    if not (settings.admin_email and settings.admin_password):
        return
    await pool().execute(
        """INSERT INTO users (id, role, name, email, password_hash) VALUES ($1, 'admin', 'Admin', $2, $3)
           ON CONFLICT (email) DO NOTHING""",
        new_id("adm"),
        settings.admin_email.strip().lower(),
        await hash_password(settings.admin_password),
    )


# Published in the README so reviewers can log in. Created only in eval mode.
DEMO_PASSWORD = "tomato-demo-2026"
DEMO_NEAR = (12.9716, 77.5946)
DEMO_MENU = [("Paneer Biryani", 249), ("Masala Dosa", 120), ("Butter Naan", 45), ("Mango Lassi", 90)]


async def ensure_demo_accounts() -> None:
    if not get_settings().eval_mode:
        return
    lat, lng = DEMO_NEAR
    password_hash = await hash_password(DEMO_PASSWORD)
    async with pool().acquire() as conn, conn.transaction():
        for role in ("customer", "restaurant", "rider", "admin"):
            # Fixed ids: two web processes starting together must not create two of each.
            created = await conn.fetchval(
                """INSERT INTO users (id, role, name, email, password_hash, home_lat, home_lng)
                   VALUES ($1,$2,$3,$4,$5,$6,$7) ON CONFLICT DO NOTHING RETURNING true""",
                f"{PREFIX[role]}_demo", role, f"Demo {role}", f"{role}@demo.tomato.example", password_hash, lat, lng,
            )  # fmt: skip
            if created and role == "restaurant":
                await conn.execute("INSERT INTO restaurants (id, lat, lng) VALUES ('res_demo', $1, $2)", lat, lng)
                await conn.executemany(
                    "INSERT INTO menu_items (id, restaurant_id, name, price) VALUES ($1, 'res_demo', $2, $3)",
                    [(f"itm_demo_{n}", name, price) for n, (name, price) in enumerate(DEMO_MENU, 1)],
                )
            elif created and role == "rider":
                await conn.execute("INSERT INTO riders (id) VALUES ('rid_demo')")
