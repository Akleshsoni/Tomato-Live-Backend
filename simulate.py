"""Run against a fresh, isolated evaluation database only."""

import asyncio, os, time, uuid, hmac, json, random, argparse
import httpx
from collections import Counter
from pathlib import Path
import math


def signed(event, secret, offset=0):
    raw = json.dumps(event).encode()
    t = str(int(time.time()) + offset)
    mac = hmac.digest(secret.encode(), t.encode() + b"." + raw, "sha256").hex()
    return dict(
        content=raw,
        headers={"Content-Type": "application/json", "X-Signature": f"t={t},v1={mac}"},
    )


def auth(a):
    return {"Authorization": "Bearer " + a["token"]}


def payment(o):
    return dict(
        id=uuid.uuid4().hex,
        type="payment.succeeded",
        data=dict(order_id=o["id"], amount=o["total"]),
    )


async def run(url, n, window=0, report=None):
    latencies = []
    positions = {}
    slots = asyncio.Semaphore(16)
    sample = {}
    random.seed(42)
    start = time.monotonic()
    async with httpx.AsyncClient(
        trust_env=False,
        base_url=url + "/api/",
        timeout=30,
        limits=httpx.Limits(max_connections=20, keepalive_expiry=1),
    ) as c:

        async def request(method, path, a=None, **kw):
            if a:
                kw.setdefault("headers", {}).update(auth(a))
            before = time.monotonic()
            async with slots:
                res = await c.request(method, path, **kw)
            latencies.append((time.monotonic() - before) * 1000)
            if path.endswith("/location") and res.is_success:
                positions[a["id"]] = kw["json"]
            res.raise_for_status()
            return res.json()

        near = dict(lat=21.14, lng=79.08)
        seed = await request(
            "POST",
            "eval/actors",
            json=dict(
                riders=100, restaurants=1, customers=1, near=near, rider_capacity=2
            ),
        )
        riders = seed["riders"]
        shop = seed["restaurants"][0]
        user = seed["customers"][0]
        assigned = {}
        accepts = Counter()
        active = Counter()
        peak = Counter()
        done = set()
        stop = asyncio.Event()

        async def pings():
            while not stop.is_set():
                await asyncio.gather(
                    *(
                        request(
                            "POST",
                            f"riders/{r['id']}/location",
                            r,
                            json=dict(
                                lat=21.14 + random.uniform(-0.01, 0.01),
                                lng=79.08 + random.uniform(-0.01, 0.01),
                            ),
                        )
                        for r in riders
                    )
                )
                try:
                    await asyncio.wait_for(stop.wait(), 5)
                except TimeoutError:
                    pass

        async def status(i, s, a):
            return await request("POST", f"orders/{i}/status", a, json={"status": s})

        async def create():
            o = await request(
                "POST",
                "orders",
                user,
                json=dict(restaurant_id=shop["id"], total=250),
                headers={"Idempotency-Key": uuid.uuid4().hex},
            )
            await request(
                "POST",
                "payments/webhook",
                **signed(payment(o), os.environ["WEBHOOK_SECRET"]),
            )
            await status(o["id"], "ACCEPTED", shop)
            await status(o["id"], "READY", shop)
            return o["id"]

        async def handle(r):
            rid = r["id"]
            path = f"riders/{rid}/offers"
            offers = (await request("GET", path, r))["offers"]

            async def deliver(f):
                i = f["order_id"]
                o = await request("POST", path + "/" + f["offer_id"] + "/accept", r)
                accepts[i] += 1
                assert i not in assigned and o["rider_id"] == rid
                assigned[i] = rid
                active[rid] += 1
                peak[rid] = max(peak[rid], active[rid])
                assert active[rid] <= 2
                await status(i, "PICKED_UP", r)
                if report and sample.get("id") not in assigned.keys() - done:
                    sample.clear()
                    sample.update(id=i, rider=rid[:6])
                    async with c.stream(
                        "GET", f"orders/{i}/track", headers=auth(user)
                    ) as stream:
                        stream.raise_for_status()
                        async for line in stream.aiter_lines():
                            if line.startswith("data: "):
                                sample["eta"] = json.loads(line[6:])["eta_seconds"]
                                break
                await asyncio.sleep(2)
                await status(i, "DELIVERED", r)
                active[rid] -= 1
                done.add(i)

            await asyncio.gather(*(deliver(f) for f in offers))

        ids = set()

        def publish(final=False):
            elapsed = time.monotonic() - start
            data = dict(
                seconds=round(elapsed, 2),
                target=n,
                sample=sample,
                ready=len(ids),
                delivered=len(done),
                pending=len(ids - assigned.keys()),
                active=sum(active.values()),
                peak=max(peak.values(), default=0),
                duplicates=sum(accepts.values()) - len(assigned),
                requests=len(latencies),
                p95_ms=round(
                    sorted(latencies)[math.ceil(len(latencies) * 0.95) - 1], 2
                ),
                riders=[
                    dict(**pos, rider=k[:6], load=active[k])
                    for k, pos in positions.items()
                ],
                complete=final,
            )
            if report:
                tmp = Path(str(report) + ".tmp")
                tmp.write_text(json.dumps(data))
                tmp.replace(report)
            if final:
                print(json.dumps({k: v for k, v in data.items() if k != "riders"}))

        async def submit(j):
            if window:
                await asyncio.sleep(window * j / n)
            ids.add(await create())

        async def consume():
            while len(done) < n:
                if time.monotonic() - start > window + 120:
                    raise TimeoutError(len(done))
                await asyncio.gather(*(handle(r) for r in riders))
                await asyncio.sleep(0.2)
            stop.set()

        async def monitor():
            while not stop.is_set():
                if report:
                    publish()
                await asyncio.sleep(0.25)

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(pings())
            tasks.create_task(monitor())
            tasks.create_task(consume())
            for j in range(n):
                tasks.create_task(submit(j))
        assert ids == done == set(assigned) and len(ids) == n
        publish(True)
        print(
            f"{len(done)} delivered | 100 riders | max active {max(peak.values())} | no duplicate assignments observed | {time.monotonic()-start:.2f}s"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--window", type=float, default=0)
    parser.add_argument("--report")
    args = parser.parse_args()
    asyncio.run(run(args.url, args.orders, args.window, args.report))
