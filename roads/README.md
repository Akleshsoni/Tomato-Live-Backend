# Central Nagpur road graph

Routing data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright). The derived database in [nagpur.json.gz](nagpur.json.gz) is distributed under the [Open Database License 1.0](https://opendatacommons.org/licenses/odbl/1-0/). The graph includes 4,318 nodes and 4,872 road segments. OSM base timestamp `2026-06-01T08:52:28Z`.

## Rebuild from OpenStreetMap

The original extraction used [Overpass](https://overpass.kumi.systems/api/interpreter) with the following Overpass QL query. Save its JSON response as `roads.json` outside the project directory. Later queries can return changed roads.

```text
[out:json][timeout:40];
way["highway"~"^(primary|secondary|tertiary|unclassified|residential|trunk|living_street|primary_link|secondary_link|tertiary_link|trunk_link)$"](21.141,79.057,21.165,79.092);
out body;
>;
out skel qt;
```

From the repository root, run `python build_roads.py ../roads.json` and then `python -m unittest -v test_roads`. The builder retains connected node coordinates, drops road areas and ways explicitly marked private or prohibited for the selected access tags, and maps direction flags to edges. Each edge contains the start and end point indices, estimated speed in km/h and one-way flag. A return edge is added at load time for two-way streets. The builder reverses negative one-way tags and treats roundabouts as one-way by default.

## Estimate limits

The bundled graph is for a small demonstration area. It uses assumed speeds of 32 km/h on trunk, 26 on primary, 23 on secondary, 20 on tertiary, 16 on residential, 10 on living streets and 17 on other included links and roads. Access to a snapped node uses 15 km/h. These are model parameters. The graph omits traffic, turn restrictions, construction and most access rules, so it is unsuitable for navigation.

Both ends of a leg must be inside the bounding box, within 160 metres of different nodes and connected in the requested direction. Otherwise the API labels its distance approximation as `straight_line` at 20 km/h. Identical coordinates yield a stationary leg. The dashboard's route drawing is illustrative. The server never sends rider or customer coordinates to an external routing provider.
