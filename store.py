"""Single event-loop process. Never await inside a write transaction."""

import os, sqlite3, time, math, secrets, asyncio, logging
from contextlib import contextmanager
from dotenv import load_dotenv
from fastapi import HTTPException

load_dotenv()
postgres = bool(os.getenv("DATABASE_URL"))
if postgres:
    import psycopg
    from psycopg.rows import dict_row

    db = psycopg.connect(
        os.environ["DATABASE_URL"],
        autocommit=True,
        row_factory=dict_row,
        connect_timeout=8,
    )

    def sql(query, args=()):
        return db.execute(query.replace("?", "%s"), args)

else:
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
    if postgres:
        with db.transaction():
            # All application writers share the same ordering, including dispatch.
            sql("SELECT pg_advisory_xact_lock(79823511)")
            yield
        return
    sql("BEGIN IMMEDIATE")
    try:
        yield
        sql("COMMIT")
    except BaseException:
        if db.in_transaction:
            sql("ROLLBACK")
        raise


schema = """
CREATE TABLE IF NOT EXISTS actors(
 seq INTEGER PRIMARY KEY,id TEXT UNIQUE,role TEXT,capacity INTEGER,
 lat REAL,lng REAL,seen REAL DEFAULT 0,last_ping REAL DEFAULT 0);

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
"""
if postgres:
    with write():
        if not one("SELECT 1 FROM pg_extension WHERE extname='postgis'"):
            raise RuntimeError("Enable PostGIS before starting Tomato")
        db.execute(
            schema.replace(
                "seq INTEGER PRIMARY KEY", "seq BIGSERIAL PRIMARY KEY"
            ).replace(" REAL", " DOUBLE PRECISION")
        )
        sql("""CREATE INDEX IF NOT EXISTS actor_location ON actors USING gist
        ((ST_SetSRID(ST_MakePoint(lng,lat),4326)::geography)) WHERE role='rider'""")
else:
    db.executescript(
        "PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;"
        + schema
        + "CREATE VIRTUAL TABLE IF NOT EXISTS geo USING rtree(seq,south,north,west,east);"
    )


def recover():
    # Restore missing timers without creating a second reservation.
    with write():
        sql(
            """INSERT INTO jobs(order_id,due)
            SELECT o.id, COALESCE(f.expires, ?) FROM orders o
            LEFT JOIN offers f ON f.order_id=o.id AND f.state='open'
            WHERE o.status='READY' AND o.rider_id IS NULL
            ON CONFLICT(order_id) DO NOTHING""",
            (now(),),
        )


def actor(a):
    return one("SELECT * FROM actors WHERE id=?", a)


def order(i):
    row = one("SELECT * FROM orders WHERE id=?", i)
    if not row:
        fail(404, "Order not found")
    return row


def ping(a, lat, lng):
    sql("UPDATE actors SET lat=?,lng=?,seen=? WHERE id=?", (lat, lng, now(), a))
    if postgres:
        return
    sql(
        "INSERT OR REPLACE INTO geo VALUES(?,?,?,?,?)",
        (actor(a)["seq"], lat, lat, lng, lng),
    )


def km(a, b, x, y):
    p, q = map(math.radians, (a, x))
    h = (
        math.sin((p - q) / 2) ** 2
        + math.cos(p) * math.cos(q) * math.sin(math.radians(b - y) / 2) ** 2
    )
    return 12742 * math.asin(math.sqrt(min(1, h)))


def load(r):
    return one(
        "SELECT count(*) AS n FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')",
        r,
    )["n"]


def nearest(o, t, radius):
    shop = actor(o["restaurant_id"])
    x, y = shop["lat"], shop["lng"]
    if postgres:
        row = one(
            """
        WITH target AS (SELECT ST_SetSRID(ST_MakePoint(?,?),4326)::geography AS pt)
        SELECT a.id FROM actors a CROSS JOIN target
        WHERE a.role='rider' AND a.seen>?
        AND ST_DWithin(ST_SetSRID(ST_MakePoint(a.lng,a.lat),4326)::geography,pt,?,false)
        AND NOT EXISTS(SELECT 1 FROM offers f WHERE f.order_id=? AND f.rider_id=a.id AND f.expires>?)
        AND a.capacity > (SELECT count(*) FROM orders WHERE rider_id=a.id AND status IN ('READY','PICKED_UP'))
          + (SELECT count(*) FROM offers WHERE rider_id=a.id AND state='open' AND expires>?)
        ORDER BY ST_SetSRID(ST_MakePoint(a.lng,a.lat),4326)::geography <-> pt, a.seq LIMIT 1
        """,
            y,
            x,
            t - 60,
            radius * 1000,
            o["id"],
            t - 30,
            t,
        )
        return row and row["id"]
    dx = radius / 110
    dy = dx / max(0.000001, math.cos(math.radians(min(90, abs(x) + dx))))
    if abs(y) + dy >= 180:
        dy = 360
    rows = sql(
        """SELECT a.* FROM geo g JOIN actors a ON a.seq=g.seq
 WHERE g.south<=? AND g.north>=? AND g.west<=? AND g.east>=? AND a.seen>?
 AND NOT EXISTS(SELECT 1 FROM offers f WHERE f.order_id=? AND f.rider_id=a.id AND f.expires>?)
 AND a.capacity > (SELECT count(*) FROM orders WHERE rider_id=a.id AND status IN ('READY','PICKED_UP'))
 + (SELECT count(*) FROM offers WHERE rider_id=a.id AND state='open' AND expires>?)""",
        (x + dx, x - dx, y + dy, y - dy, t - 60, o["id"], t - 30, t),
    )
    best = None
    for r in rows:
        d = km(x, y, r["lat"], r["lng"])
        if d <= radius and (best is None or (d, r["seq"]) < best[:2]):
            best = (d, r["seq"], r["id"])
    return best and best[2]


def dispatch():
    with write():
        t = now()
        job = one("SELECT order_id FROM jobs WHERE due<=? ORDER BY due LIMIT 1", t)
        if not job:
            return False
        i = job["order_id"]
        o = order(i)
        sql(
            "UPDATE offers SET state='expired' WHERE order_id=? AND state='open' AND expires<=?",
            (i, t),
        )
        if o["status"] != "READY" or o["rider_id"]:
            sql("DELETE FROM jobs WHERE order_id=?", (i,))
            return True
        # Under backlog widen the search, still taking the nearest eligible rider.
        surge = one("SELECT 1 FROM jobs WHERE due<=? LIMIT 1 OFFSET 19", t)
        rider = nearest(o, t, 10 if surge else 5)
        due = now() + (30 if rider else 1)
        if rider:
            sql("INSERT INTO offers VALUES(?,?,?,?,'open')", (uid(), i, rider, due))
        sql("UPDATE jobs SET due=? WHERE order_id=?", (due, i))
    return True


async def worker():
    while True:
        try:
            for _ in range(8):
                if not dispatch():
                    break
            await asyncio.sleep(0.05)
        except Exception:
            logging.exception("Dispatch failed, retrying")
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
        return order(i)
