"""Single event-loop process. Never await inside a write transaction."""

import asyncio
import logging
import math
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager

from dotenv import load_dotenv
from fastapi import HTTPException

from recovery import configure
from routes import destination, km, plan_pair

load_dotenv()
vault = configure()
db = sqlite3.connect(os.getenv("DB_PATH", "tomato.db"), isolation_level=None)
db.row_factory = sqlite3.Row
sql = db.execute


def one(query, *args):
    return sql(query, args).fetchone()


def uid():
    return secrets.token_hex(12)


def now():
    return time.time()


def fail(code, message):
    raise HTTPException(code, message)


@contextmanager
def write():
    sql("BEGIN IMMEDIATE")
    try:
        yield
        sql("COMMIT")
    except BaseException:
        if db.in_transaction:
            sql("ROLLBACK")
        raise


db.executescript("""
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS actors(
 seq INTEGER PRIMARY KEY,id TEXT UNIQUE,role TEXT,capacity INTEGER,
 lat REAL,lng REAL,seen REAL DEFAULT 0);
CREATE VIRTUAL TABLE IF NOT EXISTS geo USING rtree(seq,south,north,west,east);
CREATE TABLE IF NOT EXISTS orders(
 id TEXT PRIMARY KEY, customer_id TEXT REFERENCES actors(id),restaurant_id TEXT REFERENCES actors(id),
 idem TEXT, payload TEXT,total INTEGER,status TEXT, paid INTEGER DEFAULT 0,
 rider_id TEXT REFERENCES actors(id),created REAL,updated REAL,UNIQUE(customer_id,idem));
CREATE INDEX IF NOT EXISTS active ON orders(rider_id,status);
CREATE TABLE IF NOT EXISTS payments(id TEXT PRIMARY KEY,order_id TEXT UNIQUE REFERENCES orders(id));
CREATE TABLE IF NOT EXISTS jobs(order_id TEXT PRIMARY KEY REFERENCES orders(id),due REAL);
CREATE INDEX IF NOT EXISTS due ON jobs(due);
CREATE TABLE IF NOT EXISTS offers(id TEXT PRIMARY KEY,order_id TEXT REFERENCES orders(id),
 rider_id TEXT REFERENCES actors(id),expires REAL,state TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS exclusive_offer ON offers(order_id) WHERE state IN ('open','accepted');
CREATE INDEX IF NOT EXISTS reservations ON offers(rider_id,state,expires);
CREATE INDEX IF NOT EXISTS attempts ON offers(order_id,expires);
CREATE INDEX IF NOT EXISTS by_shop ON orders(restaurant_id,status,rider_id);
CREATE TABLE IF NOT EXISTS stops(
 order_id TEXT PRIMARY KEY REFERENCES orders(id), route_id TEXT NOT NULL,
 position INTEGER CHECK(position IN (1,2)), UNIQUE(route_id,position));
CREATE TABLE IF NOT EXISTS history(
 seq INTEGER PRIMARY KEY,order_id TEXT REFERENCES orders(id),event TEXT NOT NULL,
 at REAL NOT NULL, detail TEXT);
CREATE INDEX IF NOT EXISTS order_events ON history(order_id,seq);
CREATE INDEX IF NOT EXISTS event_counts ON history(event,at);
CREATE TABLE IF NOT EXISTS demo_actors(
 actor_id TEXT PRIMARY KEY REFERENCES actors(id), run TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS demo_groups ON demo_actors(run);
""")


def actor(a):
    return one("SELECT * FROM actors WHERE id=?", a)


def order(i):
    row = one("SELECT * FROM orders WHERE id=?", i)
    if not row:
        fail(404, "Order not found")
    return row


def ping(a, lat, lng):
    sql("UPDATE actors SET lat=?,lng=?,seen=? WHERE id=?", (lat, lng, now(), a))
    sql(
        "INSERT OR REPLACE INTO geo VALUES(?,?,?,?,?)",
        (actor(a)["seq"], lat, lat, lng, lng),
    )


def load(r):
    return one(
        "SELECT count(*) FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')",
        r,
    )[0]


def record(i, event, detail=None):
    # History is committed in the same write as the state change. Never log tokens or GPS.
    sql(
        "INSERT INTO history(order_id,event,at,detail) VALUES(?,?,?,?)",
        (i, event, now(), detail),
    )


def active(r):
    return sql(
        "SELECT * FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP') ORDER BY created,id",
        (r,),
    ).fetchall()


def make_pair(r, shop):
    orders = active(r)
    if len(orders) != 2 or any(
        one("SELECT 1 FROM stops WHERE order_id=?", o["id"]) for o in orders
    ):
        return
    pair = plan_pair(actor(shop), orders, actor)
    if pair:
        route = uid()
        for pos, i in enumerate(pair, 1):
            sql("INSERT INTO stops VALUES(?,?,?)", (i, route, pos))
            record(i, "BATCHED", f"Stop {pos} of 2")


def stop(i):
    return one("SELECT * FROM stops WHERE order_id=?", i)


def first_drop(i):
    return one(
        """SELECT o.* FROM stops a JOIN stops b ON a.route_id=b.route_id
    JOIN orders o ON o.id=b.order_id WHERE a.order_id=? AND a.position=2
    AND b.position=1 AND o.status IN ('READY','PICKED_UP')""",
        i,
    )


def rider_route(r):
    groups = {}
    for o in active(r):
        st = stop(o["id"])
        route = st["route_id"] if st else o["id"]
        shop = actor(o["restaurant_id"])
        group = groups.setdefault(
            route,
            {
                "route_id": route,
                "restaurant_id": shop["id"],
                "pickup": {"lat": shop["lat"], "lng": shop["lng"]},
                "stops": [],
            },
        )
        group["stops"].append(
            {
                "order_id": o["id"],
                "position": st["position"] if st else 1,
                "status": o["status"],
                "destination": destination(o, actor),
            }
        )
    for group in groups.values():
        group["stops"].sort(key=lambda s: s["position"])
        group["batched"] = len(group["stops"]) == 2
    return {"routes": list(groups.values())}


def pool(i):
    row = one("SELECT run FROM demo_actors WHERE actor_id=?", i)
    return row["run"] if row else None


def nearest(o, t, radius):
    shop = actor(o["restaurant_id"])
    x, y = shop["lat"], shop["lng"]
    dx = radius / 110
    dy = dx / max(0.000001, math.cos(math.radians(min(90, abs(x) + dx))))
    if abs(y) + dy >= 180:
        dy = 360
    rows = sql(
        """SELECT a.* FROM geo g JOIN actors a ON a.seq=g.seq
 WHERE g.south<=? AND g.north>=? AND g.west<=? AND g.east>=? AND a.seen>?
 AND (SELECT run FROM demo_actors WHERE actor_id=a.id) IS ?
 AND NOT EXISTS(SELECT 1 FROM offers f WHERE f.order_id=? AND f.rider_id=a.id AND f.expires>?)
 AND a.capacity > (SELECT count(*) FROM orders WHERE rider_id=a.id AND status IN ('READY','PICKED_UP'))
 + (SELECT count(*) FROM offers WHERE rider_id=a.id AND state='open' AND expires>?)""",
        (
            x + dx,
            x - dx,
            y + dy,
            y - dy,
            t - 60,
            pool(o["restaurant_id"]),
            o["id"],
            t - 30,
            t,
        ),
    )
    best = None
    for r in rows:
        d = km(x, y, r["lat"], r["lng"])
        if d <= radius and (best is None or d < best[0]):
            best = (d, r["id"])
    return best and best[1]


def dispatch_policy(o, t):
    # Per-restaurant demand. Include all waiting orders, even if retry clocks differ.
    waiting = one(
        """SELECT COUNT(*) FROM (SELECT 1 FROM orders WHERE restaurant_id=?
          AND status='READY' AND rider_id IS NULL LIMIT 10)""",
        o["restaurant_id"],
    )[0]
    if waiting >= 10:
        return 10, "SURGE"
    if t - o["updated"] >= 15:
        return 10, "WAITING"
    return 5, "NORMAL"


def dispatch():
    with write():
        t = now()
        job = one("SELECT order_id FROM jobs WHERE due<=? ORDER BY due LIMIT 1", t)
        if not job:
            return False
        i = job[0]
        o = order(i)
        expired = sql(
            "UPDATE offers SET state='expired' WHERE order_id=? AND state='open' AND expires<=?",
            (i, t),
        )
        if expired.rowcount:
            record(i, "OFFER_EXPIRED")
        if o["status"] != "READY" or o["rider_id"]:
            sql("DELETE FROM jobs WHERE order_id=?", (i,))
            return True
        radius, policy = dispatch_policy(o, t)
        rider = nearest(o, t, radius)
        due = now() + (30 if rider else 1)
        if rider:
            record(i, "OFFERED", policy)
            sql("INSERT INTO offers VALUES(?,?,?,?,'open')", (uid(), i, rider, due))
        sql("UPDATE jobs SET due=? WHERE order_id=?", (due, i))
    return True


worker_state = {"last_pass": 0.0, "failures": 0}


async def worker():
    while True:
        try:
            # Bound each burst to give HTTP and SSE tasks time on the event loop.
            busy = True
            for _ in range(8):
                if not dispatch():
                    busy = False
                    break
            worker_state["last_pass"] = now()
            await asyncio.sleep(0.003 if busy else 0.05)
        except Exception:
            worker_state["failures"] += 1
            logging.getLogger(__name__).exception("Dispatch failed, retrying")
            await asyncio.sleep(1)


def accept(r, f):
    with write():
        t = now()
        offer = one("SELECT * FROM offers WHERE id=? AND rider_id=?", f, r)
        if not offer:
            fail(404, "Offer not found")
        if offer["state"] != "open" or offer["expires"] <= t:
            fail(409, "Offer closed or expired")
        a = actor(r)
        if a["seen"] <= t - 60 or load(r) >= a["capacity"]:
            fail(409, "Rider unavailable")
        i = offer["order_id"]
        if not sql(
            "UPDATE orders SET rider_id=?,updated=? WHERE id=? AND status='READY' AND rider_id IS NULL",
            (r, t, i),
        ).rowcount:
            fail(409, "Order unavailable")
        sql("UPDATE offers SET state='accepted' WHERE id=?", (f,))
        sql("DELETE FROM jobs WHERE order_id=?", (i,))
        record(i, "ASSIGNED")
        assigned = order(i)
        make_pair(r, assigned["restaurant_id"])
        return assigned
