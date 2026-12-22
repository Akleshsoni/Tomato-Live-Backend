"""Local paced workload for benchmark.py. Exercise dispatch while previous drops are in flight."""

import asyncio
import json
import random
import time
import uuid

import httpx

from simulate import auth, payment, signed


async def run_paced(url, n, secret):
    if n not in (300, 1000) or not url.startswith("http://127.0.0.1:"):
        raise ValueError("Use the private server started by benchmark.py --paced")
    rng = random.Random(2026)
    rider_count, wave_size, interval = (500, 50, 4.8) if n == 1000 else (100, 10, 3.8)
    riders, restaurants, customers = [], [], []
    pending_customers = {}
    claimed, delivered, streamed = set(), set(), set()
    stopped = asyncio.Event()
    # Long-lived tracking sockets must never starve the POSTs that close them.
    requests = asyncio.Semaphore(36)
    async with (
        httpx.AsyncClient(
            base_url=url + "/api/",
            timeout=15,
            trust_env=False,
            # Retire idle sockets before the 5s ping interval and server timeout.
            limits=httpx.Limits(
                max_connections=40, max_keepalive_connections=40, keepalive_expiry=2
            ),
        ) as client,
        httpx.AsyncClient(
            base_url=url + "/api/",
            timeout=15,
            trust_env=False,
            limits=httpx.Limits(max_connections=240),
        ) as streams,
    ):

        async def post(path, actor=None, **kwargs):
            if actor:
                kwargs.setdefault("headers", {}).update(auth(actor))
            async with requests:
                response = await client.post(path, **kwargs)
            response.raise_for_status()
            return response.json()

        for k in range(5):
            centre = {"lat": 21.150 + k * 0.002, "lng": 79.063 + k * 0.005}
            group = await post(
                "eval/actors",
                json={
                    "near": centre,
                    "riders": rider_count // 5,
                    "restaurants": 1,
                    "customers": n // 5,
                    "rider_capacity": 2,
                },
            )
            restaurants.extend(group["restaurants"])
            customers.extend(group["customers"])
            riders.extend((r, centre) for r in group["riders"])

        async def ping():
            while not stopped.is_set():
                tick = time.monotonic()
                await asyncio.gather(
                    *(
                        post(
                            f"riders/{r['id']}/location",
                            r,
                            json={
                                "lat": p["lat"] + rng.uniform(-0.001, 0.001),
                                "lng": p["lng"] + rng.uniform(-0.001, 0.001),
                            },
                        )
                        for r, p in riders
                    )
                )
                try:
                    await asyncio.wait_for(
                        stopped.wait(), max(0.01, 5 + tick - time.monotonic())
                    )
                except TimeoutError:
                    pass

        async def place(k):
            shop = restaurants[k % 5]
            customer = customers[k]
            point = {
                "lat": rng.uniform(21.143, 21.163),
                "lng": rng.uniform(79.059, 79.090),
            }
            order = await post(
                "orders",
                customer,
                headers={"Idempotency-Key": uuid.uuid4().hex},
                json={
                    "restaurant_id": shop["id"],
                    "total": 250,
                    "delivery_location": point,
                },
            )
            await post("payments/webhook", **signed(payment(order), secret))
            i = order["id"]
            pending_customers[i] = customer
            for state in ("ACCEPTED", "READY"):
                await post(f"orders/{i}/status", shop, json={"status": state})

        async def deliver(rider, offer):
            i = offer["order_id"]
            assert i not in claimed
            claimed.add(i)
            rid = rider["id"]
            order = await post(f"riders/{rid}/offers/{offer['offer_id']}/accept", rider)
            assert order["id"] == i and order["rider_id"] == rid
            async with streams.stream(
                "GET", f"orders/{i}/track", headers=auth(pending_customers[i])
            ) as stream:
                stream.raise_for_status()
                lines = stream.aiter_lines()

                async def frame():
                    async for line in lines:
                        if line.startswith("data:"):
                            data = json.loads(line[5:])
                            assert data["id"] == i and data["rider_id"] == rid
                            return data
                    raise AssertionError("Missing delivery frame")

                first = await frame()
                assert first["status"] == "READY" and first["eta_seconds"] is not None
                await post(f"orders/{i}/status", rider, json={"status": "PICKED_UP"})
                await asyncio.sleep(4)
                await post(f"orders/{i}/status", rider, json={"status": "DELIVERED"})
                states = []
                while "DELIVERED" not in states:
                    last = await frame()
                    states.append(last["status"])
                assert "PICKED_UP" in states and last["eta_seconds"] is None
                streamed.add(i)
            delivered.add(i)

        async def poll(r):
            async with requests:
                res = await client.get(f"riders/{r['id']}/offers", headers=auth(r))
            res.raise_for_status()
            return r, res.json()["offers"]

        async with asyncio.TaskGroup() as group:
            group.create_task(ping())
            start = time.monotonic()
            for k in range(0, n, wave_size):
                await asyncio.sleep(
                    max(0, start + interval * (k // wave_size) - time.monotonic())
                )
                await asyncio.gather(*(place(j) for j in range(k, k + wave_size)))
                scheduled = set()
                while len(scheduled) < wave_size:
                    await asyncio.sleep(0.12)
                    for r, offers in await asyncio.gather(
                        *(poll(r) for r, _ in riders)
                    ):
                        for offer in offers:
                            i = offer["order_id"]
                            if i not in scheduled and i not in claimed:
                                scheduled.add(i)
                                group.create_task(deliver(r, offer))
            while len(delivered) < n:
                await asyncio.sleep(0.05)
            stopped.set()
        assert set(pending_customers) == claimed == delivered == streamed
        return {
            "restaurants": len(restaurants),
            "customers": len(customers),
            "verified_streams": len(streamed),
            "waves": n // wave_size,
            "wave_interval_seconds": interval,
        }
