import heapq
import math
import unittest

from build_roads import build
from roads import GRAPH, estimate, itinerary, shortest, snap


def dijkstra(source, target):
    queue = [(0, source)]
    visited = set()
    while queue:
        t, node = heapq.heappop(queue)
        if node in visited:
            continue
        if node == target:
            return t
        visited.add(node)
        for nxt, sec, _ in GRAPH[node]:
            if nxt not in visited:
                heapq.heappush(queue, (t + sec, nxt))
    return math.inf


class Roads(unittest.TestCase):
    def test_fastest_route_and_fallback(self):
        a, b, c = [
            {"lat": x, "lng": y}
            for x, y in [
                (21.14943, 79.0637125),
                (21.1551, 79.07935),
                (21.15629, 79.086625),
            ]
        ]
        for origin, target in [(a, b), (b, a), (b, c), (c, a)]:
            u, v = [snap(p["lat"], p["lng"])[0] for p in (origin, target)]
            self.assertAlmostEqual(shortest(u, v)[0], dijkstra(u, v))
            self.assertEqual(estimate(origin, target).mode, "road")
        self.assertEqual(estimate(a, a).seconds, 0)
        out = {"lat": 21.17, "lng": 79.087}
        self.assertEqual(estimate(c, out).mode, "straight_line")
        result = itinerary([b, c, out], 30)
        self.assertEqual(result["eta_source"], "mixed")
        self.assertEqual(
            result["eta_seconds"],
            math.ceil(estimate(b, c).seconds + estimate(c, out).seconds + 30),
        )

    def test_one_way_and_private_roads(self):
        raw = {
            "osm3s": {"timestamp_osm_base": "test"},
            "elements": [
                {"type": "node", "id": i, "lat": 21.15, "lon": 79.07 + i / 1000}
                for i in range(3)
            ],
        }
        for pair, tags in [([0, 1], {"oneway": "-1"}), ([1, 2], {"access": "private"})]:
            raw["elements"].append(
                {"type": "way", "nodes": pair, "tags": {"highway": "primary", **tags}}
            )
        data = build(raw)
        self.assertEqual(data["edges"], [[0, 1, 26, 1]])
        self.assertEqual(data["points"][0], [21.15, 79.071])
