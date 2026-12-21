"""On-device routing for central Nagpur. No customer coordinates leave the service."""

import gzip
import itertools
import json
import math
from collections import defaultdict
from functools import lru_cache
from heapq import heappop, heappush
from pathlib import Path
from typing import NamedTuple

from routes import km

DATA = Path(__file__).parent / "roads" / "nagpur.json.gz"
SOUTH, WEST, NORTH, EAST = 21.141, 79.057, 21.165, 79.092
GRID = 500


class Leg(NamedTuple):
    seconds: float
    metres: float
    mode: str


def grid(lat, lng):
    return int(lat * GRID), int(lng * GRID)


def load_graph():
    raw = json.loads(gzip.decompress(DATA.read_bytes()))
    points = raw["points"]
    adjacency = [[] for _ in points]
    cells = defaultdict(list)
    for i, p in enumerate(points):
        cells[grid(*p)].append(i)
    for a, b, speed, directed in raw["edges"]:
        m = 1000 * km(*points[a], *points[b])
        adjacency[a].append((b, m * 3.6 / speed, m))
        if not directed:
            adjacency[b].append((a, m * 3.6 / speed, m))
    return points, adjacency, cells


POINTS, GRAPH, CELLS = load_graph()


@lru_cache(maxsize=2048)
def snap(lat, lng):
    if not (SOUTH <= lat <= NORTH and WEST <= lng <= EAST):
        return None
    x, y = grid(lat, lng)
    best = (0.16, -1)
    for i in range(x - 1, x + 2):
        for j in range(y - 1, y + 2):
            for n in CELLS.get((i, j), ()):
                best = min(best, (km(lat, lng, *POINTS[n]), n))
    return (best[1], 1000 * best[0]) if best[1] != -1 else None


@lru_cache(maxsize=4096)
def shortest(a, b):
    # A straight-line lower bound at the fastest configured speed makes A* admissible.
    target = POINTS[b]
    times = {a: 0.0}
    work = [(0, 0.0, a, 0.0)]
    while work:
        _, cost, node, length = heappop(work)
        if cost > times[node]:
            continue
        if node == b:
            return cost, length
        for v, secs, m in GRAPH[node]:
            new = cost + secs
            if new < times.get(v, math.inf):
                times[v] = new
                lower = km(*POINTS[v], *target) * 3600 / 32
                heappush(work, (new + lower, new, v, length + m))
    return None


def estimate(a, b):
    start = (a["lat"], a["lng"])
    end = (b["lat"], b["lng"])
    if start == end:
        return Leg(0, 0, "stationary")
    left, right = snap(*start), snap(*end)
    if left and right and left[0] != right[0]:
        path = shortest(left[0], right[0])
        if path:
            seconds, m = path
            access = left[1] + right[1]
            return Leg(seconds + access * 3.6 / 15, m + access, "road")
    direct = km(*start, *end)
    return Leg(direct * 180, direct * 1000, "straight_line")


def itinerary(points, handling):
    legs = [estimate(a, b) for a, b in itertools.pairwise(points)]
    modes = {leg.mode for leg in legs if leg.mode != "stationary"}
    mode = next(iter(modes), "stationary") if len(modes) <= 1 else "mixed"
    return {
        "eta_seconds": math.ceil(handling + sum(x.seconds for x in legs)),
        "distance_m": round(sum(x.metres for x in legs)),
        "eta_source": mode,
    }
