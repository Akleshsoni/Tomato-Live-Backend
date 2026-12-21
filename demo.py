"""A fixed, isolated exercise of the public contract for the landing page."""

import asyncio
import logging
import time

import httpx

from simulate import auth, payment, signed
from store import now, one, sql, uid, write

# The city diagram is a local projection. Motion is accelerated, not real traffic.
PATH = [
    (99, 302),
    (164, 302),
    (205, 261),
    (205, 225),
    (284, 225),
    (358, 225),
    (409, 174),
    (482, 174),
    (516, 140),
    (585, 140),
    (619, 106),
    (710, 106),
]
SHOP, FIRST, LAST = 4, 8, len(PATH) - 1
runs = set()


def point(n):
    x, y = PATH[n]
    return {"lat": 21.16 - y * 0.000035, "lng": 79.06 + x * 0.0000375}


def purge_old_runs():
    # Safe even if an interrupted run never reached delivery. Only demo IDs qualify.
    old = sql(
        """SELECT DISTINCT d.run FROM demo_actors d JOIN actors a ON a.id=d.actor_id
        WHERE a.role='rider' AND a.seen<? LIMIT 10""",
        (now() - 3600,),
    ).fetchall()
    for row in old:
        with write():
            actors = "SELECT actor_id FROM demo_actors WHERE run=?"
            orders = "SELECT id FROM orders WHERE customer_id IN (" + actors + ")"
            for table in ("history", "stops", "jobs", "payments", "offers"):
                sql(f"DELETE FROM {table} WHERE order_id IN ({orders})", (row[0],))
            sql(f"DELETE FROM orders WHERE id IN ({orders})", (row[0],))
            sql(
                f"DELETE FROM geo WHERE seq IN (SELECT seq FROM actors WHERE id IN ({actors}))",
                (row[0],),
            )
            ids = sql(actors, (row[0],)).fetchall()
            sql("DELETE FROM demo_actors WHERE run=?", (row[0],))
            for item in ids:
                sql("DELETE FROM actors WHERE id=?", (item[0],))


def client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://internal/api/",
        trust_env=False,
    )


async def post(c, path, who=None, **kw):
    if who:
        kw.setdefault("headers", {}).update(auth(who))
    res = await c.post(path, **kw)
    res.raise_for_status()
    return res.json()


async def prepare(app, actors, secret):
    shop, user = actors["restaurants"][0], actors["customers"][0]
    ids = []
    async with client(app) as c:
        for stop, total in [(FIRST, 18900), (LAST, 25100)]:
            order = await post(
                c,
                "orders",
                user,
                json={
                    "restaurant_id": shop["id"],
                    "total": total,
                    "delivery_location": point(stop),
                },
                headers={"Idempotency-Key": uid()},
            )
            ids.append(order["id"])
            # No caller-provided order or payment data is accepted here.
            await post(c, "payments/webhook", **signed(payment(order), secret))
            await post(
                c, f"orders/{order['id']}/status", shop, json={"status": "ACCEPTED"}
            )
    return ids


async def drive(app, actors, ids):
    rider, shop = actors["riders"][0], actors["restaurants"][0]
    prefix = "riders/" + rider["id"]
    try:
        async with client(app) as c:

            async def status(i, state):
                return await post(
                    c,
                    f"orders/{i}/status",
                    shop if state == "READY" else rider,
                    json={"status": state},
                )

            await post(c, prefix + "/location", rider, json=point(0))
            await asyncio.sleep(1.4)
            for i in ids:
                await status(i, "READY")
            pending = set(ids)
            deadline = time.monotonic() + 12
            while pending:
                if time.monotonic() > deadline:
                    raise TimeoutError("No demo offer")
                offers = (
                    (await c.get(prefix + "/offers", headers=auth(rider)))
                    .raise_for_status()
                    .json()
                )
                for f in offers["offers"]:
                    if f["order_id"] in pending:
                        await post(
                            c, prefix + "/offers/" + f["offer_id"] + "/accept", rider
                        )
                        pending.remove(f["order_id"])
                if pending:
                    await asyncio.sleep(0.15)
            routes = (
                (await c.get(prefix + "/route", headers=auth(rider)))
                .raise_for_status()
                .json()["routes"]
            )
            if len(routes) != 1 or [x["order_id"] for x in routes[0]["stops"]] != ids:
                raise RuntimeError("Unexpected stop plan")
            for n in range(1, len(PATH)):
                await asyncio.sleep(1.5)
                await post(c, prefix + "/location", rider, json=point(n))
                if n == SHOP:
                    for i in ids:
                        await status(i, "PICKED_UP")
                if n in (FIRST, LAST):
                    await asyncio.sleep(0.6)
                    await status(ids[0 if n == FIRST else 1], "DELIVERED")
    except Exception:
        logging.getLogger(__name__).exception("Delivery demonstration failed")


async def start(app, actors, secret):
    ids = await prepare(app, actors, secret)
    task = asyncio.create_task(drive(app, actors, ids))
    runs.add(task)
    task.add_done_callback(runs.discard)
    return ids


async def race_order(app, actors, secret):
    """Create a fixed synthetic order. The browser drives the contested writes."""
    shop, customer = actors["restaurants"][0], actors["customers"][0]
    async with client(app) as c:

        async def place():
            return await post(
                c,
                "orders",
                customer,
                headers={"Idempotency-Key": "same-checkout"},
                json={
                    "restaurant_id": shop["id"],
                    "total": 18900,
                    "delivery_location": point(FIRST),
                },
            )

        order = await place()
        duplicate = await place()
        i = order["id"]
        status = f"orders/{i}/status"
        accepted = {"status": "ACCEPTED"}
        unpaid = await c.post(status, headers=auth(shop), json=accepted)
        event = payment(order)
        signed_body = signed(event, secret)
        invalid = await c.post("payments/webhook", **signed(event, uid()))
        await post(c, "payments/webhook", **signed_body)
        replay = await c.post("payments/webhook", **signed_body)
        await post(c, status, shop, json=accepted)
        await post(c, status, shop, json={"status": "READY"})
    return {
        "order_id": i,
        "same_order": duplicate["id"] == i,
        "unpaid_status": unpaid.status_code,
        "invalid_signature_status": invalid.status_code,
        "replay_status": replay.status_code,
    }


def race_result(i, rider):
    # This order and rider come only from server-signed claims.
    return {
        "order_id": i,
        "assignments": one(
            "SELECT count(*) FROM history WHERE order_id=? AND event='ASSIGNED'", i
        )[0],
        "accepted_offers": one(
            "SELECT count(*) FROM offers WHERE order_id=? AND rider_id=? AND state='accepted'",
            i,
            rider,
        )[0],
        "payments": one("SELECT count(*) FROM payments WHERE order_id=?", i)[0],
        "claimed": bool(
            one("SELECT 1 FROM orders WHERE id=? AND rider_id=? AND paid=1", i, rider)
        ),
        "queued": bool(one("SELECT 1 FROM jobs WHERE order_id=?", i)),
    }
