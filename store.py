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
-- All assignment paths update an existing order. Guard the final slot in SQLite too.
CREATE TRIGGER IF NOT EXISTS guard_assignment BEFORE UPDATE OF rider_id ON orders
WHEN NEW.rider_id IS NOT NULL AND OLD.rider_id IS NOT NEW.rider_id
BEGIN
  SELECT RAISE(ABORT,'invalid assignment') WHERE OLD.rider_id IS NOT NULL
    OR NEW.status!='READY' OR NEW.paid!=1
    OR NOT EXISTS (SELECT 1 FROM actors WHERE id=NEW.rider_id AND role='rider');
  SELECT RAISE(ABORT,'capacity exceeded') WHERE
    (SELECT count(*) FROM orders WHERE rider_id=NEW.rider_id AND status IN ('READY','PICKED_UP'))
    >= (SELECT capacity FROM actors WHERE id=NEW.rider_id);
END;
CREATE TABLE IF NOT EXISTS payments(id TEXT PRIMARY KEY,order_id TEXT UNIQUE REFERENCES orders(id));
CREATE TABLE IF NOT EXISTS jobs(order_id TEXT PRIMARY KEY REFERENCES orders(id),due REAL);
CREATE INDEX IF NOT EXISTS due ON jobs(due);
CREATE TABLE IF NOT EXISTS dispatch_faults(
 order_id TEXT PRIMARY KEY REFERENCES orders(id) ON DELETE CASCADE,
 attempts INTEGER NOT NULL, failed_at REAL NOT NULL,
 kind TEXT NOT NULL, parked INTEGER NOT NULL CHECK(parked IN (0,1)));
CREATE INDEX IF NOT EXISTS waiting_pickups ON orders(status,rider_id)
 WHERE status IN ('READY','PICKED_UP');
CREATE TABLE IF NOT EXISTS offers(id TEXT PRIMARY KEY,order_id TEXT REFERENCES orders(id),
 rider_id TEXT REFERENCES actors(id),expires REAL,state TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS exclusive_offer ON offers(order_id) WHERE state IN ('open','accepted');
CREATE INDEX IF NOT EXISTS reservations ON offers(rider_id,state,expires);
CREATE INDEX IF NOT EXISTS attempts ON offers(order_id,expires);
CREATE INDEX IF NOT EXISTS by_candidate ON offers(order_id,rider_id,expires,state);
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
    previous = actor(a)
    t = now()
    was_offline = previous["seen"] <= t - 60
    if previous["seen"] and was_offline:
        # A ping can beat the due worker after a long silence. Do not revive an
        # old reservation. The worker still owns expiry history and redispatch.
        sql(
            """UPDATE offers SET expires=? WHERE rider_id=?
               AND state='open' AND expires>?""",
            (previous["seen"] + 60, a, previous["seen"] + 60),
        )
    # Stationary riders still refresh the TTL. Avoid rewriting unchanged R-tree bounds.
    if previous["seen"] and (previous["lat"], previous["lng"]) == (lat, lng):
        sql("UPDATE actors SET seen=? WHERE id=?", (t, a))
    else:
        sql("UPDATE actors SET lat=?,lng=?,seen=? WHERE id=?", (lat, lng, t, a))
        sql(
            "INSERT OR REPLACE INTO geo VALUES(?,?,?,?,?)",
            (previous["seq"], lat, lat, lng, lng),
        )
    return was_offline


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
 AND NOT EXISTS(SELECT 1 FROM offers f WHERE f.order_id=? AND f.rider_id=a.id
                AND (f.expires>? OR f.state='revoked'))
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
            best = (d, r)
            if d == 0:
                break  # No eligible point can improve on an exact match.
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


def confirm_redispatch(i, shop, rider):
    """Restaurant confirms it still holds the food. The worker selects the replacement."""
    with write():
        o = order(i)
        if o["restaurant_id"] != shop:
            fail(403, "Forbidden")
        if o["status"] != "READY" or o["rider_id"] != rider:
            fail(409, "Pickup or assignment already changed")
        t = now()
        if actor(rider)["seen"] > t - 60:
            fail(409, "Rider is still online")
        revoked = sql(
            "UPDATE offers SET state='revoked' WHERE order_id=? AND rider_id=? AND state='accepted'",
            (i, rider),
        )
        if revoked.rowcount != 1:
            fail(409, "Assignment no longer active")
        # Remove both positions. The other delivery remains with its original rider.
        route = stop(i)
        if route:
            sql("DELETE FROM stops WHERE route_id=?", (route["route_id"],))
        sql("UPDATE orders SET rider_id=NULL,updated=? WHERE id=?", (t, i))
        sql("INSERT INTO jobs VALUES(?,?)", (i, t))
        record(i, "REDISPATCHED", "Restaurant confirmed food is still at pickup")
        return order(i)


def replay_dispatch(i):
    with write():
        o = order(i)
        if (
            o["status"] != "READY"
            or o["rider_id"]
            or not sql(
                "DELETE FROM dispatch_faults WHERE order_id=? AND parked=1", (i,)
            ).rowcount
        ):
            fail(409, "No parked dispatch job for this order")
        sql("INSERT INTO jobs VALUES(?,?)", (i, now()))
        record(i, "DISPATCH_RESUMED")
        return o


def attempt_dispatch(i, t):
    o = order(i)
    held = one(
        """SELECT f.id, f.expires, a.seen FROM offers f
           JOIN actors a ON a.id=f.rider_id
           WHERE f.order_id=? AND f.state='open'""",
        i,
    )
    if held:
        # A new ping moves the freshness deadline, never the 30-second offer.
        deadline = min(held["expires"], held["seen"] + 60)
        if deadline > t:
            sql("UPDATE jobs SET due=? WHERE order_id=?", (deadline, i))
            return False
        sql(
            "UPDATE offers SET state='expired',expires=? WHERE id=?",
            (deadline, held["id"]),
        )
        record(i, "OFFER_EXPIRED")
    if o["status"] != "READY" or o["rider_id"]:
        sql("DELETE FROM jobs WHERE order_id=?", (i,))
        return
    # An abandoned synthetic run must not keep creating offers after its viewer expires.
    if t - o["created"] >= 120 and pool(o["restaurant_id"]):
        sql("DELETE FROM jobs WHERE order_id=?", (i,))
        sql("UPDATE orders SET status='CANCELLED', updated=? WHERE id=?", (t, i))
        record(i, "CANCELLED", "Demo expired")
        return True
    radius, policy = dispatch_policy(o, t)
    rider = nearest(o, t, radius)
    if rider:
        expires = now() + 30
        due = min(expires, rider["seen"] + 60)
        record(i, "OFFERED", policy)
        sql(
            "INSERT INTO offers VALUES(?,?,?,?,'open')",
            (uid(), i, rider["id"], expires),
        )
    else:
        due = now() + 1
    # An empty rider pool is normal backpressure, not a worker failure.
    sql("UPDATE jobs SET due=? WHERE order_id=?", (due, i))
    return bool(rider or held)


worker_state = {"last_pass": 0.0, "failures": 0}
RETRY_SECONDS = (1, 2, 4)


def record_failure(i, kind):
    # The failed transaction has rolled back. Store only an error class, never its message.
    with write():
        previous = one("SELECT attempts FROM dispatch_faults WHERE order_id=?", i)
        attempts = (previous[0] if previous else 0) + 1
        parked = attempts > len(RETRY_SECONDS)
        sql(
            "INSERT OR REPLACE INTO dispatch_faults VALUES(?,?,?,?,?)",
            (i, attempts, now(), kind, parked),
        )
        if parked:
            sql("DELETE FROM jobs WHERE order_id=?", (i,))
            record(i, "DISPATCH_PAUSED", "Awaiting operator review")
        else:
            seconds = RETRY_SECONDS[attempts - 1]
            sql("UPDATE jobs SET due=? WHERE order_id=?", (now() + seconds, i))
            record(i, "DISPATCH_RETRY", f"Retry in {seconds}s")


def dispatch(on_change):
    # This service has one event loop and no await between claiming and processing a due job.
    job = one("SELECT order_id FROM jobs WHERE due<=? ORDER BY due LIMIT 1", now())
    if not job:
        return False
    i = job[0]
    try:
        with write():
            changed = attempt_dispatch(i, now())
            recovered = sql(
                "DELETE FROM dispatch_faults WHERE order_id=?", (i,)
            ).rowcount
            if recovered:
                record(i, "DISPATCH_RECOVERED")
    except sqlite3.OperationalError:
        # Database availability failures belong to the worker, not to an individual order.
        raise
    except Exception as error:  # noqa: BLE001 - isolate individual jobs
        worker_state["failures"] += 1
        record_failure(i, type(error).__name__)
        logging.getLogger(__name__).warning(
            "Dispatch job failed (%s)", type(error).__name__
        )
        on_change(i)
    else:
        if recovered or changed:
            on_change(i)
    return True


# Signals are hints. Only durable rows determine what the worker may dispatch.
wake = asyncio.Event()
availability = asyncio.Event()


def signal_dispatch(*, slot=False):
    if slot:
        availability.set()
    wake.set()


def advance_waiters():
    # A new slot can help unreserved orders. Never shorten a live offer or error backoff.
    # Limit speculative work when a distant rider comes online.
    t = now()
    sql(
        """UPDATE jobs SET due=? WHERE order_id IN (
        SELECT j.order_id FROM jobs j
        WHERE j.due>? AND j.due<=?
          AND NOT EXISTS(SELECT 1 FROM offers f WHERE f.order_id=j.order_id AND f.state='open')
          AND NOT EXISTS(SELECT 1 FROM dispatch_faults d WHERE d.order_id=j.order_id)
        ORDER BY j.due LIMIT 32)""",
        (t, t, t + 1),
    )


async def worker(on_change):
    while True:
        try:
            # Clear before reading. A commit after the read sets the event for wait().
            wake.clear()
            if availability.is_set():
                availability.clear()
                advance_waiters()
            for _ in range(8):
                if not dispatch(on_change):
                    break
            worker_state["last_pass"] = now()
            due = one("SELECT min(due) FROM jobs")[0]
            if due is not None and due <= now():
                await asyncio.sleep(0.003)
                continue
            # Re-read at least once a second for liveness and missed signals.
            wait = min(1.0, max(0, due - now())) if due is not None else 1.0
            try:
                await asyncio.wait_for(wake.wait(), timeout=wait)
            except TimeoutError:
                pass
        except Exception:
            worker_state["failures"] += 1
            logging.getLogger(__name__).exception(
                "Dispatch worker unavailable, retrying"
            )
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
