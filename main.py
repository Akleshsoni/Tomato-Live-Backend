import asyncio, os, json, hmac, re, jwt, time
from contextlib import asynccontextmanager, suppress
from typing import Annotated, Literal
from fastapi import FastAPI, Header, Request, Depends
from fastapi.security import HTTPBearer
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse, RedirectResponse
from pydantic import BaseModel, Field, ConfigDict
from store import (
    sql,
    one,
    uid,
    now,
    actor,
    order,
    write,
    accept,
    ping,
    worker,
    fail,
    recover,
)
from support import snapshot, answer, delay

key = os.environ["JWT_SECRET"]
if len(key) < 32:
    raise RuntimeError("Set a random JWT_SECRET of at least 32 characters")
secret = os.environ["WEBHOOK_SECRET"].encode()
if not secret:
    raise RuntimeError("Set WEBHOOK_SECRET")


@asynccontextmanager
async def lifespan(app):
    recover()
    task = asyncio.create_task(worker())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


app = FastAPI(title="Tomato Live", version="1.0", lifespan=lifespan)


def error(code, msg):
    return JSONResponse({"error": {"code": code, "message": msg}}, status_code=code)


@app.exception_handler(HTTPException)
async def http_error(req, e):
    return error(e.status_code, e.detail)


@app.exception_handler(RequestValidationError)
async def invalid(req, e):
    item = e.errors()[0]
    return error(422, ".".join(map(str, item["loc"])) + " " + item["msg"])


@app.exception_handler(Exception)
async def unexpected(req, e):
    return error(500, "Internal server error")


@app.get("/", include_in_schema=False)
async def home():
    return RedirectResponse("/docs")


@app.get("/health")
async def health():
    return {"ok": one("SELECT 1 AS ok")["ok"] == 1}


def token(i, role):
    return jwt.encode(
        dict(sub=i, role=role, exp=int(now()) + 86400), key, algorithm="HS256"
    )


async def auth(credentials=Depends(HTTPBearer(auto_error=False))):
    if not credentials:
        fail(401, "Bearer token required")
    try:
        return jwt.decode(
            credentials.credentials,
            key,
            algorithms=["HS256"],
            options={"require": ["exp", "role", "sub"]},
        )
    except jwt.InvalidTokenError:
        fail(401, "Invalid or expired token")


User = Annotated[dict, Depends(auth)]


def require(u, role, i=None):
    if u["role"] != role or (i is not None and u["sub"] != i):
        fail(403, "Forbidden")


def access(o, u):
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
    riders: Count
    restaurants: Count
    customers: Count
    near: Point
    rider_capacity: int = Field(default=2, ge=1, le=10, strict=True)


@app.post("/api/eval/actors")
async def seed(b: Seed):
    if os.getenv("ENABLE_EVAL", "").lower() not in ("1", "true"):
        fail(404, "Disabled")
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
                entry = dict(id=i, token=token(i, role))
                if role == "rider":
                    entry["capacity"] = b.rider_capacity
                    ping(i, b.near.lat, b.near.lng)
                group.append(entry)
    return result


class Item(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    quantity: int = Field(gt=0, le=100, strict=True)
    price: int = Field(gt=0, le=1000000, strict=True)


class Create(BaseModel):
    model_config = ConfigDict(extra="forbid")
    restaurant_id: str
    total: int | None = Field(default=None, gt=0, le=100000000, strict=True)
    items: list[Item] = Field(default_factory=list, max_length=100)
    delivery_location: Point | None = None


@app.post("/api/orders", status_code=201)
async def create(
    b: Create,
    u: User,
    idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
):
    require(u, "customer")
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
        if not shop or shop["role"] != "restaurant":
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
        return view(order(i))


@app.get("/api/orders/{id}")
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


@app.post("/api/payments/webhook")
async def payment(request: Request, b: Event, x_signature: Annotated[str, Header()]):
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
        return view(order(o["id"]))


class Change(BaseModel):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


steps = {
    "PLACED": "ACCEPTED",
    "ACCEPTED": "READY",
    "READY": "PICKED_UP",
    "PICKED_UP": "DELIVERED",
}


@app.post("/api/orders/{id}/status")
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
        return view(order(id))


@app.post("/api/riders/{id}/location")
async def location(id: str, b: Point, u: User):
    require(u, "rider", id)
    with write():
        if actor(id)["last_ping"] > now() - 0.1:
            fail(429, "Maximum ten pings per second")
        ping(id, b.lat, b.lng)
        sql("UPDATE actors SET last_ping=seen WHERE id=?", (id,))
    return {"online": True}


@app.get("/api/riders/{id}/offers")
async def offers(id: str, u: User):
    require(u, "rider", id)
    return {
        "offers": [
            dict(r)
            for r in sql(
                "SELECT id offer_id,order_id,expires expires_at FROM offers WHERE rider_id=? AND state='open' AND expires>?",
                (id, now()),
            )
        ]
    }


@app.post("/api/riders/{id}/offers/{offerId}/accept")
async def take(id: str, offerId: str, u: User):
    require(u, "rider", id)
    return view(accept(id, offerId))


@app.get(
    "/api/orders/{id}/track",
    responses={200: {"content": {"text/event-stream": {}}}},
    response_class=StreamingResponse,
)
async def track(id: str, u: User):
    access(order(id), u)

    async def stream():
        last = None
        while now() < u["exp"]:
            data = snapshot(order(id))
            payload = json.dumps(data)
            if payload != last:
                yield "data: " + payload + "\n\n"
                last = payload
            elif int(now()) % 15 == 0:
                yield ": alive\n\n"
            if data["status"] in ("DELIVERED", "CANCELLED"):
                break
            await asyncio.sleep(0.5)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class Ask(BaseModel):
    order_id: str
    question: str = Field(min_length=1, max_length=500)


@app.post("/api/support/ask")
async def ask(b: Ask, u: User):
    o = order(b.order_id)
    access(o, u)
    return answer(o, b.question)


@app.get("/api/ops/delays")
async def ops(u: User):
    require(u, "admin")
    return [
        {"order_id": o["id"], "reason": delay(o)}
        for o in sql(
            "SELECT * FROM orders WHERE status NOT IN ('DELIVERED','CANCELLED') ORDER BY created LIMIT 500"
        )
    ]
