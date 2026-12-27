"""Checks a model's answer against the data its tools returned, and writes the answer when there is no model."""

import re
from typing import Any

from app.db import Json

_MINUTES = re.compile(r"(\d+)(?:\s*(?:-|–|to)\s*(\d+))?[\s-]*(?:more\s+)?min", re.I)
_OTHER_NUMBERS = re.compile(r"\d+\s*(?:hours?|hrs?\b|km\b|kilomet|met(?:er|re)s?\b)|\b\d{1,2}:\d{2}\b", re.I)

# Phrases that claim a stage has been reached -> statuses in which that claim is true.
_CLAIMS = [
    (re.compile(r"\b(?:has been|was|is|been) (?:already )?delivered\b", re.I), {"DELIVERED"}),
    (re.compile(r"\b(?:has been|was|is|been) (?:already )?cancell?ed\b", re.I), {"CANCELLED"}),
    (
        re.compile(r"\b(?:has been|was|been|has|have) (?:already )?(?:picked up|collected)\b", re.I),
        {"PICKED_UP", "DELIVERED"},
    ),
    (re.compile(r"\b(?:out for delivery|on (?:its|the|their|his|her) way to you)\b", re.I), {"PICKED_UP"}),
    (
        re.compile(
            r"\bbeing (?:prepared|cooked|made)\b|\b(?:is|are|still|currently|now) (?:preparing|cooking)\b", re.I
        ),
        {"ACCEPTED"},
    ),
    (re.compile(r"\b(?:is|currently|now|already) (?:ready|cooked)\b", re.I), {"READY"}),
]
_NEGATED = re.compile(r"\b(?:not|n't|n’t|yet to|once|when|until|after|before|if)\b[^.!?]*$", re.I)


def known_minutes(value: Any, key: str = "") -> set[int]:
    if isinstance(value, dict):
        return set().union(*(known_minutes(v, k) for k, v in value.items()))
    if isinstance(value, list):
        return set().union(*(known_minutes(v, key) for v in value))
    return {value} if "minutes" in key and isinstance(value, int) and not isinstance(value, bool) else set()


def problem(
    answer: str, claimed_status: str | None, claimed_eta: int | None, status: Json, results: list[Json]
) -> str | None:
    """Why this answer may not be sent, or None when every claim is backed by data."""
    if claimed_status != status["status"]:
        return "status differs"
    minutes = known_minutes(results) | known_minutes(status)
    if claimed_eta is not None and not _near(claimed_eta, {status["eta_minutes"]} - {None}):
        return "eta differs"
    for match in _MINUTES.finditer(answer):
        if not all(_near(int(n), minutes) for n in match.groups() if n):
            return "unknown number of minutes"
    if _OTHER_NUMBERS.search(answer):
        return "unsupported time or distance"
    for pattern, statuses in _CLAIMS:
        for match in pattern.finditer(answer):
            if status["status"] not in statuses and not _NEGATED.search(answer[: match.start()]):
                return "text claims another status"
    return None


def _near(number: int, known: set[int]) -> bool:
    return any(abs(number - k) <= 1 for k in known)


def template(status: Json, delay: Json) -> str:
    where = {
        "PLACED": "Your order is placed.",
        "ACCEPTED": f"{status['restaurant']} has accepted your order and is preparing it.",
        "READY": (
            "Your food is ready and your rider is coming to collect it."
            if status["rider_assigned"]
            else "Your food is ready and we are finding a rider."
        ),
        "PICKED_UP": "Your rider has picked up the order and is on the way to you.",
        "DELIVERED": "Your order has been delivered.",
        "CANCELLED": "Your order was cancelled.",
    }[status["status"]]
    parts = [where]
    if delay["is_late"]:
        verb = "arrived" if status["status"] == "DELIVERED" else "is running"
        parts.append(f"It {verb} about {delay['minutes_late']} min later than promised.")
    if delay["reason"] not in ("ON_TIME", "CANCELLED"):
        parts.append(delay["explanation"])
    elif not delay["is_late"] and status["status"] not in ("DELIVERED", "CANCELLED"):
        parts.append("It is not running late.")
    if status["eta_minutes"] is not None:
        parts.append(f"Estimated arrival: about {status['eta_minutes']} min.")
    return " ".join(parts)
