"""Single-process SSE fan-out. Never wait for a client in a write path."""

import asyncio
import json
from collections import defaultdict

from store import active, actor, now, order
from support import snapshot

listeners = defaultdict(set)


def notify(i):
    queues = listeners.get(i)
    if not queues:
        return
    data = snapshot(order(i))
    for q in queues:
        if q.full():
            q.get_nowait()  # Drop the oldest snapshot for a slow consumer.
        q.put_nowait(data)


def notify_rider(r):
    if not listeners:
        return
    for o in active(r):
        notify(o["id"])


async def stream(i, expires):
    q = asyncio.Queue(maxsize=16)
    listeners[i].add(q)
    last = None
    try:
        data = snapshot(order(i))
        while now() < expires:
            if data != last:
                yield "data: " + json.dumps(data, separators=(",", ":")) + "\n\n"
                last = data
            if data["status"] in ("DELIVERED", "CANCELLED"):
                break
            # Recheck when GPS becomes stale even if no further ping arrives.
            timeout = min(15, expires - now())
            if data["location"] is not None:
                timeout = min(timeout, actor(data["rider_id"])["seen"] + 60 - now())
            try:
                data = await asyncio.wait_for(q.get(), timeout=max(0.01, timeout))
            except TimeoutError:
                data = snapshot(order(i))
                if data == last and now() < expires:
                    yield ": alive\n\n"
    finally:
        listeners[i].discard(q)
        if not listeners[i]:
            del listeners[i]
