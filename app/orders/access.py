from app.db import Conn
from app.errors import ApiError
from app.security import Principal


async def can_see(conn: Conn, user: Principal, order) -> bool:
    if user.role == "admin" or user.id in (order["customer_id"], order["restaurant_id"], order["rider_id"]):
        return True
    # A rider deciding on a live offer needs the pickup and drop-off.
    return user.role == "rider" and await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM offers WHERE order_id=$1 AND rider_id=$2 AND status='PENDING' AND expires_at > now())",
        order["id"],
        user.id,
    )


def not_found(order_id: str) -> ApiError:
    return ApiError(404, "ORDER_NOT_FOUND", "There is no order with this id.", {"order_id": order_id})


def forbidden() -> ApiError:
    return ApiError(403, "FORBIDDEN", "This order belongs to someone else.")
