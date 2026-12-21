"""Two-stop routing and shared distance calculations. Distances are in km."""

import json
import math


def km(a, b, x, y):
    p, q = map(math.radians, (a, x))
    h = (
        math.sin((p - q) / 2) ** 2
        + math.cos(p) * math.cos(q) * math.sin(math.radians(b - y) / 2) ** 2
    )
    return 12742 * math.asin(math.sqrt(min(1, h)))


def distance(a, b):
    return km(a["lat"], a["lng"], b["lat"], b["lng"])


def destination(o, actor):
    target = json.loads(o["payload"])["delivery_location"] or actor(o["customer_id"])
    return {"lat": target["lat"], "lng": target["lng"]}


def plan_pair(shop, orders, actor):
    """Shortest drop sequence with a bounded detour for the second customer."""
    if len(orders) != 2 or any(
        o["status"] != "READY" or o["restaurant_id"] != shop["id"] for o in orders
    ):
        return None
    first, second = sorted(
        orders,
        key=lambda o: (distance(shop, destination(o, actor)), o["created"], o["id"]),
    )
    a, b = destination(first, actor), destination(second, actor)
    direct = distance(shop, b)
    path = distance(shop, a) + distance(a, b)
    if path - direct > max(0.25, 0.25 * direct):
        return None
    return [first["id"], second["id"]]
