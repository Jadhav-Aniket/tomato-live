"""Chooses one rider for one order. It only reads; the reservation afterwards is what is safe under races."""

from dataclasses import dataclass

from app.config import get_settings
from app.db import Conn, Record
from app.dispatch import surge
from app.geo import store
from app.geo.eta import distance_m
from app.geo.store import Nearby


@dataclass(frozen=True)
class Match:
    rider_id: str
    distance_m: float
    reason: str  # nearest | batched


@dataclass(frozen=True)
class Search:
    match: Match | None
    exhausted: bool  # the widest radius was searched
    skipped_tried: bool  # someone was in range but already had this offer in this round


def _tier(rider: Nearby) -> int:
    """Nearest wins within a tier. A phone that went quiet would cost the order a full offer timeout."""
    if rider.provisional:
        return 2
    return 1 if rider.silent_s > get_settings().rider_stale_seconds else 0


async def pick(conn: Conn, order: Record, round_: int, attempt: int) -> Search:
    settings = get_settings()
    lat, lng = order["pickup_lat"], order["pickup_lng"]
    pressure = await surge.measure(conn, lat, lng)
    # Calm: widen one step per retry, so a close rider wins. Surge: look everywhere at once.
    step = len(settings.search_radii_m) - 1 if pressure.active else min(attempt, len(settings.search_radii_m) - 1)
    exhausted = step == len(settings.search_radii_m) - 1

    near = await store.nearby(lat, lng, settings.search_radii_m[step])
    if not near:
        return Search(None, exhausted, False)
    tried = {
        r["rider_id"]
        for r in await conn.fetch(
            """SELECT rider_id FROM offers WHERE order_id = $1
             AND ((status = 'EXPIRED' AND round = $2)
               OR (status = 'DECLINED' AND responded_at > now() - make_interval(secs => $3)))""",
            order["id"],
            round_,
            settings.decline_cooldown_seconds,
        )
    }
    free_ids = {
        r["id"]
        for r in await conn.fetch(
            "SELECT id FROM riders WHERE id = ANY($1::text[]) AND load < capacity", [n.rider_id for n in near]
        )
    }
    free = [n for n in near if n.rider_id in free_ids]
    candidates = sorted((n for n in free if n.rider_id not in tried), key=lambda n: (_tier(n), n.distance_m))
    if not candidates:
        return Search(None, exhausted, bool(free))

    best = candidates[0]
    batch = await _batchable(conn, order, candidates, best, 2.0 if pressure.active else 1.0)
    if batch:
        return Search(Match(batch.rider_id, batch.distance_m, "batched"), exhausted, False)
    return Search(Match(best.rider_id, best.distance_m, "nearest"), exhausted, False)


async def _batchable(conn: Conn, order: Record, candidates: list[Nearby], best: Nearby, slack: float) -> Nearby | None:
    """A rider already collecting nearby whose current customer is roughly on the way to this one."""
    s = get_settings()
    reachable = {
        n.rider_id: n
        for n in candidates
        if _tier(n) == _tier(best) and n.distance_m <= best.distance_m + s.batch_extra_approach_m * slack
    }
    held = await conn.fetch(
        """SELECT rider_id, min(pickup_lat) pickup_lat, min(pickup_lng) pickup_lng,
                  min(drop_lat) drop_lat, min(drop_lng) drop_lng
           FROM orders WHERE rider_id = ANY($1::text[]) AND status IN ('READY', 'PICKED_UP')
           GROUP BY rider_id HAVING count(*) = 1 AND bool_and(status = 'READY')""",
        list(reachable),
    )
    pickup, drop = (order["pickup_lat"], order["pickup_lng"]), (order["drop_lat"], order["drop_lng"])
    options = []
    for h in held:
        first_drop = (h["drop_lat"], h["drop_lng"])
        gap = distance_m(*first_drop, *drop)
        detour = distance_m(*pickup, *first_drop) + gap - distance_m(*pickup, *drop)
        limit = s.batch_dropoff_gap_m * slack
        if (
            distance_m(h["pickup_lat"], h["pickup_lng"], *pickup) <= s.batch_pickup_gap_m * slack
            and gap <= limit
            and detour <= limit
        ):
            options.append((detour, h["rider_id"]))
    return reachable[min(options)[1]] if options else None
