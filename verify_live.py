"""Check the API contract, acceptance race and four tracking sessions on your own hosted evaluation service."""

import argparse
import asyncio
import json
import time

import httpx


async def check_contract(client):
    (await client.get("docs")).raise_for_status()
    schema = (await client.get("openapi.json")).raise_for_status().json()
    for method, paths in {
        "post": [
            "eval/actors",
            "orders",
            "orders/{id}/status",
            "riders/{id}/location",
            "riders/{id}/offers/{offerId}/accept",
            "payments/webhook",
            "support/ask",
        ],
        "get": ["orders/{id}", "orders/{id}/track", "riders/{id}/offers"],
    }.items():
        for path in paths:
            assert method in schema["paths"]["/api/" + path], path
    return schema["info"]["version"]


async def check_race(client):
    # This scoped probe cannot accept an offer from another session.
    run = (await client.post("api/demo/race")).raise_for_status().json()
    assert run["same_order"] and run["unpaid_status"] == 409
    assert run["invalid_signature_status"] == 401 and run["replay_status"] == 409
    headers = {"Authorization": "Bearer " + run["token"]}
    path = f"api/riders/{run['rider_id']}/offers"
    for _ in range(12):
        offers = (
            (await client.get(path, headers=headers))
            .raise_for_status()
            .json()["offers"]
        )
        if offers:
            break
        await asyncio.sleep(0.1)
    assert len(offers) == 1 and offers[0]["order_id"] == run["order_id"]
    claim = path + "/" + offers[0]["offer_id"] + "/accept"
    replies = await asyncio.gather(
        *(client.post(claim, headers=headers) for _ in range(20))
    )
    assert len({r.headers["x-request-id"] for r in replies}) == 20
    codes = [r.status_code for r in replies]
    assert sorted(codes) == [200] + [409] * 19, sorted(codes)
    accepted = replies[codes.index(200)].json()
    assert accepted["id"] == run["order_id"] and accepted["rider_id"] == run["rider_id"]
    result = (
        (await client.get("api/demo/race/result", headers=headers))
        .raise_for_status()
        .json()
    )
    assert (
        result["order_id"] == run["order_id"]
        and result["claimed"]
        and not result["queued"]
    )
    assert result["assignments"] == result["accepted_offers"] == result["payments"] == 1
    return {
        "attempts": len(codes),
        "accepted": codes.count(200),
        "conflicts": codes.count(409),
        "committed_assignments": result["assignments"],
        "committed_payments": result["payments"],
    }


async def check_support(client, order_id, headers):
    for question, language, intent in [
        ("Where is my order?", "en", "status"),
        ("Why is it late?", "en", "delay"),
        ("मेरा पेमेंट हुआ और ऑर्डर कब आएगा?", "hi", "payment"),
    ]:
        response = await client.post(
            "api/support/ask",
            headers=headers,
            json={"order_id": order_id, "question": question},
        )
        reply = response.raise_for_status().json()
        assert reply["language"] == language and intent in reply["intents"]
        assert reply["id"] == order_id and reply["status"] == "DELIVERED"
        assert reply["eta_seconds"] is None and reply["location"] is None
        if intent == "payment":
            assert reply["evidence"]["get_payment_state"]["paid"]


async def measure(base_url):
    async with httpx.AsyncClient(
        base_url=base_url.rstrip("/") + "/",
        trust_env=not base_url.startswith(("http://127.0.0.1:", "http://localhost:")),
        timeout=60,
        limits=httpx.Limits(max_connections=24),
    ) as client:
        (await client.get("health")).raise_for_status()
        version = await check_contract(client)
        race = await check_race(client)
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

        async def session(n):
            response = (await client.post("api/demo/start")).raise_for_status().json()
            headers = {"Authorization": "Bearer " + response["token"]}
            a, b = await asyncio.gather(
                *(track(i, headers) for i in response["orders"])
            )
            assert a["rider"] == b["rider"]
            if n == 0:
                await check_support(client, a["id"], headers)
            return a, b

        pairs = await asyncio.gather(*(session(n) for n in range(4)))
        rows = [item for pair in pairs for item in pair]
        assert len({r["id"] for r in rows}) == 8
        assert len({r["rider"] for r in rows}) == 4
        status = (await client.get("api/status")).raise_for_status().json()
        return {
            "api_version": version,
            "service_status": status["status"],
            "checkpoint_state": status["checkpoint_state"],
            "acceptance_race": race,
            "support_questions_verified": 3,
            "sessions": len(pairs),
            "verified_orders": len(rows),
            "streams": len(rows),
            "frames": sum(r["frames"] for r in rows),
            "single_assignment_histories": len(rows),
            "distinct_riders": len(pairs),
            "max_ready_to_first_offer_ms": round(max(r["offer"] for r in rows), 2),
            "max_ready_to_assignment_ms": round(max(r["accept"] for r in rows), 2),
            "slowest_first_frame_from_start_s": round(max(r["first"] for r in rows), 2),
            "tracking_and_support_elapsed_s": round(time.monotonic() - start, 2),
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
