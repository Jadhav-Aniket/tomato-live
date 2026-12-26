import math

ROAD_FACTOR = 1.35  # streets are longer than straight lines
DEFAULT_KMH, MIN_KMH, MAX_KMH = 22.0, 12.0, 45.0
HANDOVER_S = 90  # parking and handing food over, per stop


def distance_m(a_lat: float, a_lng: float, b_lat: float, b_lng: float) -> float:
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(b_lng - a_lng) / 2) ** 2
    return 2 * 6_371_000 * math.asin(min(1.0, math.sqrt(h)))


def travel_s(metres: float, kmh: float | None = None) -> float:
    # A rider at a red light has speed 0; clamping stops the ETA from exploding.
    kmh = min(MAX_KMH, max(MIN_KMH, kmh or DEFAULT_KMH))
    return metres * ROAD_FACTOR / (kmh / 3.6)


def route_s(points: list[tuple[float, float]], kmh: float | None = None) -> float:
    """Travel time along the points plus one handover at each stop between the first and the last."""
    legs = sum(travel_s(distance_m(*a, *b), kmh) for a, b in zip(points, points[1:], strict=False))
    return legs + HANDOVER_S * max(0, len(points) - 2)
