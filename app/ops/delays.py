"""Why is an order slow? Fixed rules over recorded facts, so the same order always gets the same reason."""

from dataclasses import dataclass
from datetime import datetime

from app.orders.view import OrderView

NO_RIDER_AFTER_S = 15
LATE_GRACE_S = 120

EXPLANATION = {
    "ON_TIME": "The order is running to plan.",
    "PAYMENT_PENDING": "Payment has not been confirmed yet, so the restaurant has not started.",
    "AWAITING_RESTAURANT": "The restaurant has not accepted the order yet.",
    "KITCHEN_DELAY": "The restaurant needed longer than planned to prepare the food.",
    "NO_RIDER_AVAILABLE": "The food is ready, but no rider nearby is free yet.",
    "OFFERS_TIMED_OUT": "Riders were asked but did not take the order, so it is moving to the next rider.",
    "RIDER_OFFLINE": "The rider's phone has stopped sending its location.",
    "BATCHED_ROUTE": "The rider is delivering another order on the same route first.",
    "RIDER_SLOW": "The ride is taking longer than planned.",
    "CANCELLED": "The order was cancelled.",
}


@dataclass(frozen=True)
class Delay:
    reason: str
    is_late: bool
    minutes_late: int
    evidence: dict

    def json(self) -> dict:
        return {
            "reason": self.reason,
            "explanation": EXPLANATION[self.reason],
            "is_late": self.is_late,
            "minutes_late": self.minutes_late,
            "evidence": self.evidence,
        }


def _between(start: datetime | None, end: datetime | None) -> int | None:
    return round((end - start).total_seconds()) if start and end else None


def classify(found: OrderView) -> Delay:
    o, now = found.row, found.row["db_now"]
    eta = found.eta_seconds()
    end_s = _between(o["promised_at"], o["delivered_at"] or now) if o["promised_at"] else None
    # For a live order, late means the prediction passes the promise, even if the promise is still ahead.
    late_s = 0 if end_s is None else end_s + (0 if o["delivered_at"] else eta or 0)
    is_late = late_s > LATE_GRACE_S and found.status != "CANCELLED"

    kitchen_s = max(0, _between(o["ready_due_at"], o["ready_at"] or now) or 0)
    waiting_s = _between(o["ready_at"], o["assigned_at"] or now) or 0
    missed = o["offers_expired"] + o["offers_declined"]
    evidence = {
        "kitchen_over_plan_seconds": kitchen_s,
        "rider_search_seconds": waiting_s,
        "offers_timed_out": o["offers_expired"],
        "offers_declined": o["offers_declined"],
        "batched": o["batched"],
        "stops_ahead": len(o["stops_ahead"]),
    }

    def reason() -> str:
        if found.status == "CANCELLED":
            return "CANCELLED"
        if found.status == "PLACED":
            return "AWAITING_RESTAURANT" if o["payment_status"] == "PAID" else "PAYMENT_PENDING"
        if found.status == "ACCEPTED":
            return "KITCHEN_DELAY" if kitchen_s > 0 else "ON_TIME"
        if found.status == "READY" and not o["rider_id"]:
            if missed:
                return "OFFERS_TIMED_OUT"
            offered = o["offers_pending"] > 0
            return "NO_RIDER_AVAILABLE" if waiting_s >= NO_RIDER_AFTER_S and not offered else "ON_TIME"
        if found.rider_active and not (found.rider and found.rider.online):
            return "RIDER_OFFLINE"
        if not is_late:
            return "ON_TIME"
        # Delivered or riding late: blame the stage that lost the most time.
        search = "OFFERS_TIMED_OUT" if missed else "NO_RIDER_AVAILABLE"
        cause, lost = max((("KITCHEN_DELAY", kitchen_s), (search, waiting_s)), key=lambda c: c[1])
        if lost >= late_s / 2:
            return cause
        return "BATCHED_ROUTE" if o["batched"] or o["stops_ahead"] else "RIDER_SLOW"

    return Delay(reason(), is_late, max(1, round(late_s / 60)) if is_late else 0, evidence)
