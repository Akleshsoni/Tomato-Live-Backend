"""Bounded SSE fan-out. Reconnect from durable milestones without storing GPS trails."""

import asyncio
import json
from collections import defaultdict

from store import active, actor, fail, now, one, order, sql
from support import snapshot

listeners = defaultdict(set)
MAX_MILESTONES = 32


def resume_position(i, last_id):
    if last_id is None:
        return 0
    prefix, _, seq = last_id.rpartition(".")
    if prefix != i or len(seq) > 18 or not seq.isascii() or not seq.isdigit():
        fail(422, "Invalid event ID for this order")
    if not one("SELECT 1 FROM history WHERE order_id=? AND seq=?", i, int(seq)):
        fail(409, "Unknown event ID. Reconnect without Last-Event-ID.")
    return int(seq)


def capture(i):
    # No await between reading state and observing the corresponding commit position.
    return (
        snapshot(order(i)),
        one("SELECT max(seq) FROM history WHERE order_id=?", i)[0] or 0,
    )


def milestones(i, first, last):
    rows = sql(
        """SELECT event,at,detail FROM history
        WHERE order_id=? AND seq>? AND seq<=? ORDER BY seq DESC LIMIT ?""",
        (i, first, last, MAX_MILESTONES + 1),
    ).fetchall()
    return [dict(row) for row in rows[:MAX_MILESTONES][::-1]], len(
        rows
    ) > MAX_MILESTONES


def notify(i):
    queues = listeners.get(i)
    if not queues:
        return
    item = capture(i)
    for q in queues:
        if q.full():
            q.get_nowait()
        q.put_nowait(item)


def notify_rider(r):
    if not listeners:
        return
    for o in active(r):
        notify(o["id"])


async def stream(i, expires, cursor=None):
    q = asyncio.Queue(maxsize=16)
    listeners[i].add(q)
    previous = None
    try:
        data, position = capture(i)
        while now() < expires:
            if data != previous or (cursor is not None and cursor != position):
                payload = data
                prefix = ""
                if cursor is not None:
                    events, truncated = (
                        milestones(i, cursor, position)
                        if cursor != position
                        else ([], False)
                    )
                    payload = {**data, "milestones": events, "truncated": truncated}
                    prefix = f"id: {i}.{position}\n"
                    cursor = position
                yield prefix + "data: " + json.dumps(
                    payload, separators=(",", ":")
                ) + "\n\n"
                previous = data
            if data["status"] in ("DELIVERED", "CANCELLED"):
                break
            timeout = min(15, expires - now())
            if data["location"] is not None:
                timeout = min(timeout, actor(data["rider_id"])["seen"] + 60 - now())
            try:
                data, position = await asyncio.wait_for(
                    q.get(), timeout=max(0.01, timeout)
                )
            except TimeoutError:
                data, position = capture(i)
                if (
                    data == previous
                    and (cursor is None or cursor == position)
                    and now() < expires
                ):
                    yield ": alive\n\n"
    finally:
        listeners[i].discard(q)
        if not listeners[i]:
            del listeners[i]
