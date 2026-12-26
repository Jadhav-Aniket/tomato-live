"""The only place that knows which status may follow which, and who may move it."""

from typing import Literal

from app.errors import ApiError

Status = Literal["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]

_KITCHEN = frozenset({"restaurant", "admin"})
_ROAD = frozenset({"rider", "admin"})
_EARLY_CANCEL = frozenset({"customer", "restaurant", "admin"})

TRANSITIONS: dict[tuple[str, str], frozenset[str]] = {
    ("PLACED", "ACCEPTED"): _KITCHEN,
    ("ACCEPTED", "READY"): _KITCHEN,
    ("READY", "PICKED_UP"): _ROAD,
    ("PICKED_UP", "DELIVERED"): _ROAD,
    ("PLACED", "CANCELLED"): _EARLY_CANCEL,
    ("ACCEPTED", "CANCELLED"): _EARLY_CANCEL,
    # Food is cooked: the customer can no longer cancel, the restaurant still can.
    ("READY", "CANCELLED"): _KITCHEN,
}


def roles_for_target(target: str) -> set[str]:
    return {role for (_, to), roles in TRANSITIONS.items() if to == target for role in roles}


def check(current: str, target: str, role: str) -> None:
    if role not in roles_for_target(target):
        if target == "PLACED":
            raise _illegal(current, target)
        raise ApiError(403, "FORBIDDEN", f"A {role} cannot set an order to {target}.")
    if role not in TRANSITIONS.get((current, target), frozenset()):
        raise _illegal(current, target)


def _illegal(current: str, target: str) -> ApiError:
    allowed = sorted(to for (frm, to) in TRANSITIONS if frm == current)
    return ApiError(
        409,
        "ILLEGAL_TRANSITION",
        f"An order cannot go from {current} to {target} here.",
        {"from": current, "to": target, "allowed": allowed},
    )
