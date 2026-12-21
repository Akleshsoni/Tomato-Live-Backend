"""Build the small offline road graph from Overpass OSM JSON. See roads/README.md."""

import gzip
import json
import sys
from pathlib import Path

SPEED = {
    "trunk": 32,
    "primary": 26,
    "secondary": 23,
    "tertiary": 20,
    "residential": 16,
    "living_street": 10,
}


def build(raw):
    coords = {
        x["id"]: [round(x["lat"], 7), round(x["lon"], 7)]
        for x in raw["elements"]
        if x["type"] == "node"
    }
    nodes = {}
    edges = []
    for w in raw["elements"]:
        if w["type"] != "way":
            continue
        tags = w["tags"]
        if (
            any(
                tags.get(k) in {"no", "private"}
                for k in ("motor_vehicle", "vehicle", "access", "motorcycle")
            )
            or tags.get("area") == "yes"
        ):
            continue
        speed = SPEED.get(tags["highway"], 17)
        one = tags.get(
            "oneway", "yes" if tags.get("junction") == "roundabout" else "no"
        )
        for f, t in zip(w["nodes"], w["nodes"][1:]):
            if f == t or not all(i in coords for i in (f, t)):
                continue
            if one == "-1":
                f, t = t, f
            a = nodes.setdefault(f, len(nodes))
            b = nodes.setdefault(t, len(nodes))
            edges.append([a, b, speed, int(one in ("1", "true", "yes", "-1"))])
    if not edges:
        raise ValueError("No road edges found")
    return {
        "source": "© OpenStreetMap contributors, ODbL 1.0",
        "as_of": raw["osm3s"]["timestamp_osm_base"],
        "points": [coords[i] for i in nodes],
        "edges": edges,
    }


if __name__ == "__main__":
    data = build(json.loads(Path(sys.argv[1]).read_bytes()))
    print(len(data["points"]), len(data["edges"]))
    Path("roads/nagpur.json.gz").write_bytes(
        gzip.compress(json.dumps(data, separators=(",", ":")).encode(), mtime=0)
    )
