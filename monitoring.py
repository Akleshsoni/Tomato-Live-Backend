"""Bounded in-process metrics. No request bodies, bearer tokens, URLs or IDs in labels."""

import logging
import math
import time
from collections import Counter, defaultdict, deque
from uuid import uuid4

from store import now, one, sql, vault, worker_state

log = logging.getLogger(__name__)
started = time.monotonic()
totals = Counter()
samples = deque(maxlen=512)
timings = defaultdict(lambda: deque(maxlen=128))


def percentile(values, percent=95):
    if not values:
        return None
    return round(sorted(values)[math.ceil(len(values) * percent / 100) - 1], 2)


class Observe:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        start = time.monotonic()
        request_id = uuid4().hex
        recorded = False

        def record(status):
            nonlocal recorded
            recorded = True
            ms = (time.monotonic() - start) * 1000
            route = getattr(scope.get("route"), "path", "unmatched")
            key = scope["method"] + " " + route
            if not key.startswith(("GET ", "POST ", "HEAD ")):
                key = "other"
            totals[status // 100] += 1
            if status == 429:
                totals["limited"] += 1
            if route.startswith("/api/") and route != "/api/status":
                timings[key].append(ms)
                samples.append((status, ms))
            if status >= 500 or ms > 1000:
                log.warning(
                    "request_id=%s route=%s status=%s headers_ms=%.1f",
                    request_id,
                    key,
                    status,
                    ms,
                )

        async def wrapped(message):
            if message["type"] == "http.response.start":
                record(message["status"])
                message.setdefault("headers", []).append(
                    (b"x-request-id", request_id.encode())
                )
            await send(message)

        try:
            await self.app(scope, receive, wrapped)
        except Exception:
            if not recorded:
                record(500)
            raise


def incidents():
    t = now()
    faults = sql(
        """SELECT f.order_id, f.attempts, f.kind, f.failed_at, f.parked, j.due AS next_attempt
       FROM dispatch_faults f LEFT JOIN jobs j ON j.order_id=f.order_id
       ORDER BY f.parked DESC,f.failed_at LIMIT 100"""
    )
    stale = sql(
        """SELECT o.id AS order_id, o.status, o.rider_id, a.seen AS last_ping
       FROM orders o JOIN actors a ON o.rider_id=a.id
       WHERE o.status IN ('READY','PICKED_UP') AND a.seen<=?
       ORDER BY a.seen LIMIT 100""",
        (t - 60,),
    )
    return {
        "dispatch": [dict(r) for r in faults],
        "stale_riders": [
            dict(
                r,
                action=(
                    "confirm_with_restaurant"
                    if r["status"] == "READY"
                    else "contact_rider"
                ),
            )
            for r in stale
        ],
    }


def status():
    t = now()
    oldest = one("SELECT min(due) FROM jobs WHERE due<=?", t)[0]
    backlog = max(0, t - oldest) if oldest else 0
    lag = max(0, t - worker_state["last_pass"])
    errors = sum(code >= 500 for code, _ in samples)
    p95 = percentile([ms for _, ms in samples])
    warnings = []
    parked = one("SELECT count(*) FROM dispatch_faults WHERE parked=1")[0]
    if parked:
        warnings.append("Dispatch jobs awaiting review")
    if lag > 5:
        warnings.append("Worker heartbeat stale")
    if backlog > 5:
        warnings.append("Dispatch queue behind schedule")
    if len(samples) >= 20 and errors / len(samples) > 0.05:
        warnings.append("Elevated server errors")
    if len(samples) >= 20 and p95 > 1000:
        warnings.append("High API latency")
    checkpoint_state = vault.state if vault else "disabled"
    if checkpoint_state == "error":
        warnings.append("Recovery checkpoint failed")
    return {
        "status": "degraded" if warnings else "ok",
        "alerts": warnings,
        "parked_jobs": parked,
        "retrying_jobs": one("SELECT count(*) FROM dispatch_faults WHERE parked=0")[0],
        "queued_jobs": one("SELECT count(*) FROM jobs")[0],
        "recent_offers_ms": recent_offers(24),
        "uptime_seconds": round(time.monotonic() - started),
        "sample_count": len(samples),
        "response_p95_ms": p95,
        "server_errors": errors,
        "worker_lag_ms": round(lag * 1000),
        "oldest_due_ms": round(backlog * 1000),
        "road_coverage": "Central Nagpur",
        "checkpoint_enabled": vault is not None,
        "checkpoint_state": checkpoint_state,
    }


def recent_offers(limit):
    # Bound history work to recent first offers. Return timings only, oldest first.
    recent = sql(
        """SELECT h.at - (SELECT min(r.at) FROM history r WHERE r.order_id=h.order_id AND r.event='READY')
        FROM history h WHERE h.event='OFFERED' AND NOT EXISTS (
        SELECT 1 FROM history earlier WHERE earlier.order_id=h.order_id AND earlier.event='OFFERED' AND earlier.seq<h.seq)
        ORDER BY h.at DESC LIMIT ?""",
        (limit,),
    )
    return [round(1000 * row[0], 2) for row in recent if row[0] is not None][::-1]


def diagnostics():
    return {
        "summary": status(),
        "rate_limited_total": totals["limited"],
        "server_errors_total": totals[5],
        "route_p95_ms": {name: percentile(values) for name, values in timings.items()},
        "first_offer_p95_ms": percentile(recent_offers(500)),
        "checkpoint_time": vault.last_success if vault else None,
        "last_verified_at": vault.last_verified if vault else None,
        "checkpoint_failures": vault.failures if vault else 0,
    }
