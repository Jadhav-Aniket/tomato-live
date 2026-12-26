import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, InvalidHashError
from fastapi import Depends, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import get_settings
from app.errors import ApiError

_hasher = PasswordHasher()
_bearer = HTTPBearer(auto_error=False, description="JWT from /api/auth/login or /api/eval/actors")
ROLES = ("customer", "restaurant", "rider", "admin")


@dataclass(frozen=True)
class Principal:
    id: str
    role: str


async def hash_password(password: str) -> str:
    return await asyncio.to_thread(_hasher.hash, password)


async def verify_password(stored: str, password: str) -> bool:
    try:
        return await asyncio.to_thread(_hasher.verify, stored, password)
    except (Argon2Error, InvalidHashError):
        return False


def issue_token(user_id: str, role: str) -> str:
    settings = get_settings()
    now = datetime.now(UTC)
    claims = {"sub": user_id, "role": role, "iat": now, "exp": now + timedelta(hours=settings.jwt_ttl_hours)}
    return jwt.encode(claims, settings.jwt_secret, algorithm="HS256")


def decode_token(token: str) -> Principal:
    try:
        claims = jwt.decode(token, get_settings().jwt_secret, algorithms=["HS256"], options={"require": ["sub", "exp"]})
    except jwt.PyJWTError:
        raise _unauthenticated("The access token is invalid or has expired.") from None
    if claims.get("role") not in ROLES:
        raise _unauthenticated("The access token is invalid or has expired.")
    return Principal(claims["sub"], claims["role"])


def _unauthenticated(message: str) -> ApiError:
    return ApiError(401, "UNAUTHENTICATED", message, headers={"WWW-Authenticate": "Bearer"})


Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]


async def current_user(credentials: Credentials) -> Principal:
    if credentials is None:
        raise _unauthenticated("Send an Authorization: Bearer <token> header.")
    return decode_token(credentials.credentials)


async def current_user_or_query(
    credentials: Credentials,
    token: Annotated[str | None, Query(description="JWT, for browser EventSource clients")] = None,
) -> Principal:
    if credentials is not None:
        return decode_token(credentials.credentials)
    if token:
        return decode_token(token)
    raise _unauthenticated("Send an Authorization: Bearer <token> header or a ?token= parameter.")


CurrentUser = Annotated[Principal, Depends(current_user)]


def require(*roles: str):
    async def check(user: CurrentUser) -> Principal:
        if user.role not in roles:
            raise ApiError(403, "FORBIDDEN", f"This action needs the role: {' or '.join(roles)}.")
        return user

    return check


def ensure_self_or_admin(user: Principal, owner_id: str) -> None:
    if user.role != "admin" and user.id != owner_id:
        raise ApiError(403, "FORBIDDEN", "You can only use your own resources.")
