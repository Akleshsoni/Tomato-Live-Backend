"""Small offline intent classifier. Only tools can supply order facts."""

import re, json, math
from collections import Counter
from store import actor, now, km


def snapshot(o):
    s = o["status"]
    data = dict(
        id=o["id"], status=s, rider_id=o["rider_id"], location=None, eta_seconds=None
    )
    if s in ("DELIVERED", "CANCELLED") or not o["rider_id"]:
        return data
    r = actor(o["rider_id"])
    if now() - r["seen"] >= 60:
        return data
    x, y = r["lat"], r["lng"]
    data["location"] = dict(lat=x, lng=y)
    target = json.loads(o["payload"])["delivery_location"] or actor(o["customer_id"])
    seconds = 0
    if s == "READY":
        shop = actor(o["restaurant_id"])
        seconds = 60 + km(x, y, shop["lat"], shop["lng"]) * 180
        x, y = shop["lat"], shop["lng"]
    seconds += km(x, y, target["lat"], target["lng"]) * 180
    data["eta_seconds"] = math.ceil(seconds)
    return data


def delay(o):
    s = o["status"]
    age = now() - o["updated"]
    if s in ("DELIVERED", "CANCELLED"):
        return "CLOSED"
    if not o["paid"]:
        return "AWAITING_PAYMENT"
    if s == "PLACED":
        return "AWAITING_RESTAURANT"
    if s == "ACCEPTED" and age > 900:
        return "LONG_PREPARATION"
    if s == "READY" and not o["rider_id"]:
        return "AWAITING_RIDER"
    if o["rider_id"] and now() - actor(o["rider_id"])["seen"] >= 60:
        return "STALE_LOCATION"
    if s == "READY" and age > 600:
        return "LONG_PICKUP"
    if s == "PICKED_UP" and age > 1800:
        return "LONG_DELIVERY"
    return "NO_CONFIRMED_DELAY"


def words(q):
    return re.findall("[a-z]+", q.lower())


training = {
    "status": "where is my order track location rider eta when delivery status show where now food",
    "delay": "why is my order late delayed delay slow taking long reason why waiting still late overdue",
}
counts = {k: Counter(words(v)) for k, v in training.items()}
vocab = set().union(*counts.values())


def classify(q):
    tokens = [w for w in words(q) if w in vocab]

    def score(k):
        c = counts[k]
        return sum(math.log((c[w] + 1) / (c.total() + len(vocab))) for w in tokens)

    return max(counts, key=score)


def answer(o, q):
    intent = classify(q)
    tools = {"get_order_tracking": snapshot, "classify_delay": delay}
    facts = {name: fn(o) for name, fn in tools.items()}
    data = facts["get_order_tracking"]
    reason = facts["classify_delay"]
    msg = "Order status is " + data["status"] + "."
    if intent == "delay":
        msg += " Current signal: " + reason.lower().replace("_", " ") + "."
    if data["location"]:
        loc = data["location"]
        msg += f" Rider at {loc['lat']:.5f}, {loc['lng']:.5f}. Estimated arrival in {data['eta_seconds']} seconds."
    elif data["status"] not in ("DELIVERED", "CANCELLED"):
        msg += " Live location and ETA unavailable."
    return dict(
        answer=msg, intent=intent, delay_reason=reason, tools=list(tools), **data
    )
