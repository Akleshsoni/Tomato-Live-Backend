import asyncio
import hmac
import os
import re
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Annotated, Literal

import jwt
from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException

import demo
import monitoring
import schemas
from limits import limit
from recovery import checkpoint_loop
from store import (
    accept,
    actor,
    confirm_redispatch,
    db,
    fail,
    now,
    one,
    order,
    ping,
    pool,
    record,
    replay_dispatch,
    rider_route,
    signal_dispatch,
    sql,
    uid,
    vault,
    worker,
    worker_state,
    write,
)
from support import answer, delay
from tracking import listeners, notify, notify_rider, resume_position, stream

key = os.environ["JWT_SECRET"]
if len(key) < 32:
    raise RuntimeError("Set a random JWT_SECRET of at least 32 characters")
secret = os.environ["WEBHOOK_SECRET"].encode()
if not secret:
    raise RuntimeError("Set WEBHOOK_SECRET")


@asynccontextmanager
async def lifespan(app):
    task = asyncio.create_task(worker(notify))
    stop = asyncio.Event()
    saver = asyncio.create_task(checkpoint_loop(db, vault, stop)) if vault else None
    try:
        yield
    finally:
        for run in list(demo.runs):
            run.cancel()
        await asyncio.gather(*demo.runs, return_exceptions=True)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        if saver:
            stop.set()
            await saver


app = FastAPI(
    title="Tomato Live",
    version="1.6",
    responses={
        422: {"model": schemas.ErrorResponse, "description": "Validation error"},
        "default": {
            "model": schemas.ErrorResponse,
            "description": "Request rejected. See error.code and error.message.",
        },
    },
    lifespan=lifespan,
    description="Create evaluation actors, authorize with the matching role, then follow one order from signed payment to delivery. [Interactive demo](/) · [Setup and test accounts](https://github.com/Akleshsoni/Tomato-Live-Backend#api-walkthrough)",
)


app.add_middleware(monitoring.Observe)


def error(code, msg):
    return JSONResponse({"error": {"code": code, "message": msg}}, status_code=code)


@app.exception_handler(HTTPException)
async def http_error(req, e):
    res = error(e.status_code, e.detail)
    if e.headers:
        res.headers.update(e.headers)
    return res


@app.exception_handler(RequestValidationError)
async def invalid(req, e):
    item = e.errors()[0]
    return error(422, ".".join(map(str, item["loc"])) + " " + item["msg"])


@app.exception_handler(Exception)
async def unexpected(req, e):
    return error(500, "Internal server error")


WEB = Path(__file__).parent / "web"
app.mount("/assets", StaticFiles(directory=WEB), name="assets")


@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
async def home():
    return FileResponse(
        WEB / "index.html",
        headers={
            "Cache-Control": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
        },
    )


@app.get("/health")
async def health():
    if now() - worker_state["last_pass"] > 10:
        fail(503, "Dispatch worker unavailable")
    one("SELECT 1 FROM jobs LIMIT 1")
    return {"ok": True}


def token(i, role):
    return jwt.encode(
        {"sub": i, "role": role, "exp": int(now()) + 86400}, key, algorithm="HS256"
    )


bearer = Depends(HTTPBearer(auto_error=False))


async def auth(credentials=bearer):
    if not credentials:
        fail(401, "Bearer token required")
    try:
        user = jwt.decode(
            credentials.credentials,
            key,
            algorithms=["HS256"],
            options={"require": ["exp", "role", "sub"]},
        )
    except jwt.InvalidTokenError:
        fail(401, "Invalid or expired token")
    if user["role"] != "admin":
        current = actor(user["sub"])
        role = {"observer": "customer", "probe": "rider"}.get(
            user["role"], user["role"]
        )
        if not current or current["role"] != role:
            fail(401, "Actor unavailable. Request fresh test credentials.")
    return user


User = Annotated[dict, Depends(auth)]


def require(u, role, i=None):
    if u["role"] != role or (i is not None and u["sub"] != i):
        fail(403, "Forbidden")


def access(o, u):
    if u["role"] == "observer" and u["sub"] == o["customer_id"]:
        return
    if u["role"] != "admin":
        require(u, "customer", o["customer_id"])


def view(o):
    return {
        **{
            k: o[k]
            for k in (
                "id",
                "customer_id",
                "restaurant_id",
                "status",
                "total",
                "rider_id",
            )
        },
        "paid": bool(o["paid"]),
    }


class Point(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


Count = Annotated[int, Field(ge=0, le=500, strict=True)]


class Seed(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "riders": 2,
                    "restaurants": 1,
                    "customers": 1,
                    "near": {"lat": 21.14, "lng": 79.08},
                    "rider_capacity": 2,
                }
            ]
        }
    )
    riders: Count
    restaurants: Count
    customers: Count
    near: Point
    rider_capacity: int = Field(default=2, ge=1, le=10, strict=True)


@app.post(
    "/api/eval/actors",
    summary="Create test actors and issue bearer tokens",
    response_model=schemas.Actors,
    tags=["Evaluation"],
)
async def seed(b: Seed, request: Request):
    if os.getenv("ENABLE_EVAL", "").lower() not in ("1", "true"):
        fail(404, "Disabled")
    limit("actors", request.client.host if request.client else "local", 40, 1)
    return create_actors(b)


def create_actors(b, run=None):
    result = {}
    with write():
        for role in ("rider", "restaurant", "customer"):
            group = result[role + "s"] = []
            for _ in range(getattr(b, role + "s")):
                i = uid()
                sql(
                    "INSERT INTO actors(id,role,capacity,lat,lng) VALUES(?,?,?,?,?)",
                    (i, role, b.rider_capacity, b.near.lat, b.near.lng),
                )
                if run:
                    sql("INSERT INTO demo_actors VALUES(?,?)", (i, run))
                entry = {"id": i, "token": token(i, role)}
                if role == "rider":
                    entry["capacity"] = b.rider_capacity
                    ping(i, b.near.lat, b.near.lng)
                group.append(entry)
    if b.riders and not run:
        signal_dispatch(slot=True)
    return result


class Item(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    quantity: int = Field(gt=0, le=100, strict=True)
    price: int = Field(gt=0, le=1000000, strict=True)


class Create(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "restaurant_id": "REPLACE_WITH_RESTAURANT_ID",
                    "total": 250,
                    "delivery_location": {"lat": 21.15, "lng": 79.10},
                }
            ]
        },
    )
    restaurant_id: str
    total: int | None = Field(default=None, gt=0, le=100000000, strict=True)
    items: list[Item] = Field(default_factory=list, max_length=100)
    delivery_location: Point | None = None


@app.post(
    "/api/orders",
    summary="Place an order with an idempotency key",
    response_model=schemas.Order,
    tags=["Orders"],
    status_code=201,
)
async def create(
    b: Create,
    u: User,
    idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
):
    require(u, "customer")
    limit("create", u["sub"], 500, 30)
    if not idempotency_key.strip():
        fail(422, "Empty key")
    total = sum(x.quantity * x.price for x in b.items) if b.items else b.total
    if not total or total > 100000000 or (b.total and total != b.total):
        fail(422, "Invalid total or items")
    payload = b.model_dump_json()
    with write():
        old = one(
            "SELECT * FROM orders WHERE customer_id=? AND idem=?",
            u["sub"],
            idempotency_key,
        )
        if old:
            if old["payload"] != payload:
                fail(409, "Key reused for different request")
            return view(old)
        shop = actor(b.restaurant_id)
        if (
            not shop
            or shop["role"] != "restaurant"
            or pool(b.restaurant_id) != pool(u["sub"])
        ):
            fail(404, "Unknown restaurant")
        i = uid()
        sql(
            "INSERT INTO orders(id,customer_id,restaurant_id,idem,payload,total,status,created,updated) VALUES(?,?,?,?,?,?,'PLACED',?,?)",
            (
                i,
                u["sub"],
                b.restaurant_id,
                idempotency_key,
                payload,
                total,
                now(),
                now(),
            ),
        )
        record(i, "PLACED")
        return view(order(i))


@app.get(
    "/api/orders/{id}",
    summary="Read an order",
    response_model=schemas.Order,
    tags=["Orders"],
)
async def get(id: str, u: User):
    o = order(id)
    if u["role"] in ("restaurant", "rider"):
        require(u, u["role"], o[u["role"] + "_id"] or "-")
    else:
        access(o, u)
    return view(o)


class EventData(BaseModel):
    order_id: str
    amount: int = Field(gt=0, strict=True)


class Event(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    type: Literal["payment.succeeded"]
    data: EventData


@app.post(
    "/api/payments/webhook",
    summary="Verify a signed payment event",
    response_model=schemas.Order,
    tags=["Payments"],
)
async def payment(request: Request, b: Event, x_signature: Annotated[str, Header()]):
    """Sign timestamp, a dot and the unmodified body bytes with HMAC-SHA256. Use X-Signature in the format t=UNIX_SECONDS,v1=HEX. Replays return HTTP 409."""
    match = re.fullmatch(r"t=(\d{1,12}),\s*v1=([a-f0-9]{64})", x_signature)
    if not match or abs(now() - int(match[1])) > 300:
        fail(401, "Invalid timestamp")
    expected = hmac.digest(
        secret, match[1].encode() + b"." + await request.body(), "sha256"
    ).hex()
    if not hmac.compare_digest(expected, match[2]):
        fail(401, "Bad signature")
    with write():
        o = order(b.data.order_id)
        if (
            o["status"] != "PLACED"
            or o["paid"]
            or one("SELECT 1 FROM payments WHERE id=?", b.id)
        ):
            fail(409, "Duplicate or closed payment")
        if b.data.amount != o["total"]:
            fail(422, "Amount mismatch")
        sql("INSERT INTO payments VALUES(?,?)", (b.id, o["id"]))
        sql("UPDATE orders SET paid=1,updated=? WHERE id=?", (now(), o["id"]))
        record(o["id"], "PAID")
    notify(o["id"])
    return view(order(o["id"]))


class Change(BaseModel):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


steps = {
    "PLACED": "ACCEPTED",
    "ACCEPTED": "READY",
    "READY": "PICKED_UP",
    "PICKED_UP": "DELIVERED",
}


@app.post(
    "/api/orders/{id}/status",
    summary="Advance or cancel an order",
    response_model=schemas.Order,
    tags=["Orders"],
)
async def change(id: str, b: Change, u: User):
    with write():
        o = order(id)
        s = b.status
        if s == "CANCELLED":
            if u["role"] != "admin":
                if u["role"] == "customer":
                    require(u, "customer", o["customer_id"])
                    if o["status"] != "PLACED":
                        fail(409, "Already accepted")
                else:
                    require(u, "restaurant", o["restaurant_id"])
            if o["status"] not in ("PLACED", "ACCEPTED", "READY"):
                fail(409, "Cannot cancel")
            sql("DELETE FROM jobs WHERE order_id=?", (id,))
            sql("DELETE FROM dispatch_faults WHERE order_id=?", (id,))
            sql(
                "UPDATE offers SET state='closed' WHERE order_id=? AND state IN ('open','accepted')",
                (id,),
            )
        else:
            if steps.get(o["status"]) != s or not o["paid"]:
                fail(409, "Illegal transition or unpaid")
            if s in ("READY", "ACCEPTED"):
                require(u, "restaurant", o["restaurant_id"])
            elif not o["rider_id"]:
                fail(409, "No assigned rider")
            else:
                require(u, "rider", o["rider_id"])
            if s == "READY":
                sql("INSERT INTO jobs VALUES(?,?)", (id, now()))
        sql("UPDATE orders SET status=?,updated=? WHERE id=?", (s, now(), id))
        record(id, s)
    if s == "READY":
        signal_dispatch()
    elif s == "DELIVERED" or (s == "CANCELLED" and o["status"] == "READY"):
        signal_dispatch(slot=True)
    if not o["rider_id"] or s in ("DELIVERED", "CANCELLED"):
        notify(id)
    if o["rider_id"]:
        notify_rider(o["rider_id"])
    return view(order(id))


class Redispatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rider_id: str = Field(min_length=1, max_length=100)
    food_at_restaurant: bool = Field(strict=True)


@app.post(
    "/api/orders/{id}/redispatch",
    tags=["Orders"],
    response_model=schemas.Order,
    summary="Confirm a stale rider has not collected the food",
)
async def redispatch(id: str, b: Redispatch, u: User):
    """The owning restaurant must confirm custody. Only READY orders with 60 seconds of rider silence qualify. A successful call queues a fresh search."""
    require(u, "restaurant")
    if not b.food_at_restaurant:
        fail(409, "Confirm that the food is at the restaurant")
    updated = confirm_redispatch(id, u["sub"], b.rider_id)
    signal_dispatch(slot=True)
    notify(id)
    notify_rider(b.rider_id)
    return view(updated)


@app.get(
    "/api/ops/incidents",
    tags=["Operations"],
    response_model=schemas.Incidents,
    summary="List failed jobs and deliveries with lost GPS",
)
async def incidents(u: User):
    require(u, "admin")
    return monitoring.incidents()


@app.post(
    "/api/ops/dispatch/{id}/retry",
    tags=["Operations"],
    response_model=schemas.Order,
    summary="Requeue a paused job after resolving the fault",
)
async def retry_dispatch(id: str, u: User):
    require(u, "admin")
    o = replay_dispatch(id)
    signal_dispatch()
    notify(id)
    return view(o)


@app.post(
    "/api/riders/{id}/location",
    summary="Record rider GPS coordinates",
    response_model=dict[str, bool],
    tags=["Riders"],
)
async def location(id: str, b: Point, u: User):
    require(u, "rider", id)
    limit("location", id, 1, 10)
    with write():
        was_offline = ping(id, b.lat, b.lng)
    if was_offline:
        signal_dispatch(slot=True)
    notify_rider(id)
    return {"online": True}


def check_offer_access(u, rider_id):
    if u["role"] == "probe":
        require(u, "probe", rider_id)
        limit("probe", rider_id, 50, 2)
    else:
        require(u, "rider", rider_id)


@app.get(
    "/api/riders/{id}/offers",
    summary="List outstanding offers",
    response_model=schemas.Offers,
    tags=["Riders"],
)
async def offers(id: str, u: User):
    check_offer_access(u, id)
    t = now()
    if actor(id)["seen"] <= t - 60:
        return {"offers": []}
    return {
        "offers": [
            dict(r)
            for r in sql(
                "SELECT id offer_id,order_id,expires expires_at FROM offers WHERE rider_id=? AND state='open' AND expires>?",
                (id, t),
            )
        ]
    }


@app.post(
    "/api/riders/{id}/offers/{offerId}/accept",
    summary="Claim an offer before expiry",
    response_model=schemas.Order,
    tags=["Riders"],
)
async def take(id: str, offerId: str, u: User):
    check_offer_access(u, id)
    assigned = accept(id, offerId)
    notify_rider(id)
    return view(assigned)


@app.get(
    "/api/riders/{id}/route",
    summary="Inspect the rider's active delivery route",
    response_model=schemas.Plan,
    tags=["Riders"],
)
async def route(id: str, u: User):
    """Active pickup groups and ordered drop-offs for the signed-in rider."""
    require(u, "rider", id)
    return rider_route(id)


@app.get(
    "/api/orders/{id}/timeline",
    summary="Read committed order milestones",
    response_model=schemas.Timeline,
    tags=["Orders"],
)
async def timeline(id: str, u: User):
    """Committed order milestones. Does not include tokens, GPS or other orders."""
    access(order(id), u)
    return {
        "events": [
            dict(row)
            for row in sql(
                "SELECT event,at,detail FROM history WHERE order_id=? ORDER BY seq",
                (id,),
            )
        ]
    }


@app.get(
    "/api/orders/{id}/track",
    tags=["Orders"],
    responses={200: {"content": {"text/event-stream": {}}}},
    response_class=StreamingResponse,
)
async def track(
    id: str,
    u: User,
    resume: bool = False,
    last_event_id: Annotated[str | None, Header(max_length=100)] = None,
):
    """Stream current order snapshots as SSE. Use resume=true for milestone IDs. On reconnect send Last-Event-ID to receive missed milestones alongside fresh tracking data. A truncated history can be read at /timeline."""
    access(order(id), u)
    cursor = (
        resume_position(id, last_event_id)
        if resume or last_event_id is not None
        else None
    )
    return StreamingResponse(
        stream(id, u["exp"], cursor),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class Ask(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {"order_id": "REPLACE_WITH_ORDER_ID", "question": "Where is my order?"}
            ]
        }
    )
    order_id: str
    question: str = Field(min_length=1, max_length=500)


@app.post(
    "/api/support/ask",
    summary="Ask about location, delay, ETA, payment, cancellation, dispatch, route or latest event",
    response_model=schemas.SupportReply,
    tags=["Support"],
)
async def ask(b: Ask, u: User):
    """Ask one or more questions separated by punctuation, and, aur or और. This is a read-only lookup. Evidence lists the results of extra tools used for the reply."""
    o = order(b.order_id)
    access(o, u)
    limit("support", u["sub"], 20, 2)
    if not b.question.strip():
        fail(422, "Question cannot be blank")
    return answer(o, b.question)


@app.get(
    "/api/ops/delays",
    summary="Review delay signals",
    response_model=list[schemas.Delay],
    tags=["Operations"],
)
async def ops(u: User):
    require(u, "admin")
    return [
        {"order_id": o["id"], "reason": delay(o)}
        for o in sql(
            "SELECT * FROM orders WHERE status NOT IN ('DELIVERED','CANCELLED') ORDER BY created LIMIT 500"
        )
    ]


@app.post(
    "/api/ops/checkpoint",
    tags=["Operations"],
    response_model=schemas.Checkpoint,
    summary="Save and verify an encrypted checkpoint",
)
async def checkpoint(u: User):
    """Admin only. Read back the committed checkpoint and open a disposable copy for SQLite checks."""
    require(u, "admin")
    if not vault:
        fail(409, "Remote checkpoints disabled")
    limit("checkpoint", "instance", 1, 1 / 30)
    try:
        return await vault.checkpoint(verify=True)
    except Exception:  # noqa: BLE001 - keep connection errors out of the API
        fail(503, "Checkpoint verification failed")


@app.get(
    "/api/ops/metrics",
    summary="Inspect dispatch counters",
    response_model=schemas.Metrics,
    tags=["Operations"],
)
async def metrics(u: User):
    """Database counters plus per-process worker and SSE statistics."""
    require(u, "admin")
    t = now()
    return {
        "orders": {
            row[0]: row[1]
            for row in sql("SELECT status,count(*) FROM orders GROUP BY status")
        },
        "online_riders": one(
            "SELECT count(*) FROM actors WHERE role='rider' AND seen>?", t - 60
        )[0],
        "due_jobs": one("SELECT count(*) FROM jobs WHERE due<=?", t)[0],
        "open_offers": one(
            "SELECT count(*) FROM offers WHERE state='open' AND expires>?", t
        )[0],
        "batched_routes": one("SELECT count(distinct route_id) FROM stops")[0],
        "surge_offers": one(
            "SELECT count(*) FROM history WHERE event='OFFERED' AND detail='SURGE'"
        )[0],
        "streams": sum(map(len, listeners.values())),
        "worker_failures": worker_state["failures"],
        "diagnostics": monitoring.diagnostics(),
        "worker_lag_seconds": round(t - worker_state["last_pass"], 3),
    }


@app.post(
    "/api/demo/start",
    summary="Start an isolated two-order demo",
    response_model=schemas.Demo,
    tags=["Evaluation"],
    status_code=201,
)
async def start_demo(request: Request):
    """Run two synthetic orders. Returned observer access is read-only for five minutes."""
    if os.getenv("ENABLE_EVAL", "").lower() not in ("1", "true"):
        fail(404, "Disabled")
    limit("demo", request.client.host if request.client else "local", 5, 1 / 15)
    if len(demo.runs) >= 12:
        fail(429, "Demo busy. Try again in 20 seconds.")
    demo.purge_old_runs()
    actors = create_actors(
        Seed(
            riders=1,
            restaurants=1,
            customers=1,
            near=demo.point(demo.SHOP),
            rider_capacity=2,
        ),
        run=uid(),
    )
    ids = await demo.start(app, actors, secret.decode())
    access_token = jwt.encode(
        {
            "sub": actors["customers"][0]["id"],
            "role": "observer",
            "exp": int(now()) + 300,
        },
        key,
        algorithm="HS256",
    )
    return JSONResponse(
        {"orders": ids, "token": access_token},
        status_code=201,
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/api/status",
    tags=["Operations"],
    summary="Anonymous API response times and dispatch health",
    response_model=schemas.ServiceStatus,
)
async def api_status():
    return JSONResponse(monitoring.status(), headers={"Cache-Control": "no-store"})


@app.post(
    "/api/demo/race",
    summary="Create one isolated offer for a concurrency test",
    tags=["Evaluation"],
    status_code=201,
    response_model=schemas.RaceStart,
)
async def race(request: Request):
    """Issue a 90-second token limited to offer polling, acceptance and this run's audit. Only synthetic input is signed."""
    if os.getenv("ENABLE_EVAL", "").lower() not in ("1", "true"):
        fail(404, "Disabled")
    limit("race", request.client.host if request.client else "local", 3, 1 / 20)
    demo.purge_old_runs()
    actors = create_actors(
        Seed(
            riders=1,
            restaurants=1,
            customers=1,
            near=demo.point(demo.SHOP),
            rider_capacity=1,
        ),
        run=uid(),
    )
    rider = actors["riders"][0]["id"]
    checks = await demo.race_order(app, actors, secret.decode())
    token = jwt.encode(
        {
            "sub": rider,
            "role": "probe",
            "order": checks["order_id"],
            "exp": int(now()) + 90,
        },
        key,
        algorithm="HS256",
    )
    return JSONResponse(
        {**checks, "rider_id": rider, "token": token},
        status_code=201,
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/api/demo/race/result",
    summary="Read the committed results of this test",
    response_model=schemas.RaceResult,
    tags=["Evaluation"],
)
async def race_report(u: User):
    require(u, "probe")
    return JSONResponse(
        demo.race_result(u["order"], u["sub"]), headers={"Cache-Control": "no-store"}
    )
