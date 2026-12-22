"""Check four isolated demo sessions on your own hosted evaluation service."""

import argparse
import asyncio
import json
import time

import httpx


async def measure(base_url):
    async with httpx.AsyncClient(
        base_url=base_url.rstrip("/") + "/",
        trust_env=not base_url.startswith(("http://127.0.0.1:", "http://localhost:")),
        timeout=60,
        limits=httpx.Limits(max_connections=16),
    ) as client:
        (await client.get("health")).raise_for_status()
        start = time.monotonic()

        async def track(order_id, headers):
            path = f"api/orders/{order_id}"
            first = None
            frames = 0
            timed = False
            rider = None
            positions = set()
            final = None
            async with client.stream("GET", path + "/track", headers=headers) as res:
                res.raise_for_status()
                async for line in res.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    d = json.loads(line[5:])
                    first = first or time.monotonic() - start
                    frames += 1
                    assert d["id"] == order_id
                    if d["rider_id"]:
                        rider = rider or d["rider_id"]
                        assert rider == d["rider_id"]
                    if d["location"]:
                        positions.add((d["location"]["lat"], d["location"]["lng"]))
                        timed |= (
                            d["eta_source"] == "road" and d["eta_seconds"] is not None
                        )
                    final = d
            assert (
                final
                and final["status"] == "DELIVERED"
                and final["eta_seconds"] is None
            )
            assert final["location"] is None and timed and rider and len(positions) > 1
            timeline = (
                (await client.get(path + "/timeline", headers=headers))
                .raise_for_status()
                .json()
            )
            events = timeline["events"]
            assert [row["event"] for row in events] == [
                "PLACED",
                "PAID",
                "ACCEPTED",
                "READY",
                "OFFERED",
                "ASSIGNED",
                "BATCHED",
                "PICKED_UP",
                "DELIVERED",
            ]
            times = {row["event"]: row["at"] for row in events}
            return {
                "rider": rider,
                "id": order_id,
                "first": first,
                "frames": frames,
                "offer": (times["OFFERED"] - times["READY"]) * 1000,
                "accept": (times["ASSIGNED"] - times["READY"]) * 1000,
            }

        async def session():
            response = (await client.post("api/demo/start")).raise_for_status().json()
            headers = {"Authorization": "Bearer " + response["token"]}
            a, b = await asyncio.gather(
                *(track(i, headers) for i in response["orders"])
            )
            assert a["rider"] == b["rider"]
            return a, b

        pairs = await asyncio.gather(*(session() for _ in range(4)))
        rows = [item for pair in pairs for item in pair]
        assert len({r["id"] for r in rows}) == 8
        assert len({r["rider"] for r in rows}) == 4
        return {
            "sessions": len(pairs),
            "verified_orders": len(rows),
            "streams": len(rows),
            "frames": sum(r["frames"] for r in rows),
            "single_assignment_histories": len(rows),
            "distinct_riders": len(pairs),
            "max_ready_to_first_offer_ms": round(max(r["offer"] for r in rows), 2),
            "max_ready_to_assignment_ms": round(max(r["accept"] for r in rows), 2),
            "slowest_first_frame_from_start_s": round(max(r["first"] for r in rows), 2),
            "total_elapsed_s": round(time.monotonic() - start, 2),
        }


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run without -O to keep assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "base_url", help="Your own running evaluation deployment, including scheme"
    )
    args = parser.parse_args()
    print(json.dumps(asyncio.run(measure(args.base_url)), indent=2))
