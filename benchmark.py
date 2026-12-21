"""Start a temporary local server, drive real HTTP requests, then audit its event history."""

import argparse
import asyncio
import json
import math
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import httpx

from paced import run_paced
from simulate import run


def audit(db, n):
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert not db.execute("PRAGMA foreign_key_check").fetchall()
    assert (
        db.execute(
            "SELECT COUNT(*) FROM orders WHERE status='DELIVERED' AND paid=1"
        ).fetchone()[0]
        == n
    )
    assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM dispatch_faults").fetchone()[0] == 0
    assert (
        db.execute(
            "SELECT COUNT(*) FROM history WHERE event IN ('DISPATCH_RETRY','DISPATCH_PAUSED')"
        ).fetchone()[0]
        == 0
    )
    assert (
        db.execute("SELECT COUNT(*) FROM offers WHERE state='open'").fetchone()[0] == 0
    )
    assert db.execute("""SELECT COUNT(*) FROM offers f JOIN orders o ON f.order_id=o.id
          WHERE f.state='accepted' AND f.rider_id=o.rider_id""").fetchone()[0] == n
    load = Counter()
    peak = 0
    seen = set()
    ready = {}
    latencies = {}
    assignments = []
    duplicate = violations = 0
    for i, kind, t, r, capacity in db.execute(
        """SELECT h.order_id,h.event,h.at,o.rider_id,a.capacity
             FROM history h JOIN orders o ON o.id=h.order_id JOIN actors a ON a.id=o.rider_id
             ORDER BY h.seq"""
    ):
        if kind == "READY":
            ready[i] = t
        if kind == "OFFERED":
            latencies.setdefault(i, t - ready[i])
        if kind == "ASSIGNED":
            assignments.append(t - ready[i])
            duplicate += i in seen
            seen.add(i)
            load[r] += 1
            peak = max(peak, load[r])
            violations += load[r] > capacity
        if kind == "DELIVERED":
            assert i in seen
            load[r] -= 1
            assert load[r] >= 0
    assert len(seen) == len(latencies) == n and not any(load.values())
    assert not duplicate and not violations
    values = sorted(latencies.values())
    assignments.sort()

    def pct(p):
        return round(values[math.ceil(n * p) - 1], 3)

    return {
        "delivered": n,
        "riders": db.execute(
            "SELECT COUNT(*) FROM actors WHERE role='rider'"
        ).fetchone()[0],
        "duplicate_assignments": duplicate,
        "capacity_violations": violations,
        "peak_active": peak,
        "ready_to_first_offer_seconds": {
            "p50": pct(0.5),
            "p95": pct(0.95),
            "max": pct(1),
        },
        "ready_to_accept_p95_seconds": round(assignments[math.ceil(0.95 * n) - 1], 3),
        "two_stop_routes": db.execute(
            "SELECT count(distinct route_id) FROM stops"
        ).fetchone()[0],
    }


async def benchmark(n=300, paced=False):
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "benchmark.db"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        env = dict(
            os.environ,
            ENABLE_EVAL="true",
            RECOVERY_DATABASE_URL="",
            WEBHOOK_SECRET=secrets.token_hex(),
            JWT_SECRET=secrets.token_hex(),
            DB_PATH=str(db_path),
        )
        proc = await asyncio.to_thread(
            subprocess.Popen,
            [
                sys.executable,
                "-m",
                "uvicorn",
                "main:app",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            env=env,
            cwd=Path(__file__).resolve().parent,
        )
        try:
            async with httpx.AsyncClient(trust_env=False) as client:
                for _ in range(120):
                    try:
                        if (await client.get(url + "/health")).is_success:
                            break
                    except httpx.ConnectError:
                        pass
                    await asyncio.sleep(0.1)
                else:
                    raise RuntimeError("Local service failed to start")
            start = time.monotonic()
            workload = run_paced if paced else run
            extra = await asyncio.wait_for(workload(url, n, env["WEBHOOK_SECRET"]), 120)
            elapsed = round(time.monotonic() - start, 2)
        finally:
            proc.terminate()
            proc.wait(timeout=10)
        db = sqlite3.connect(db_path)
        try:
            report = audit(db, n)
            print(
                json.dumps(
                    {"elapsed_seconds": elapsed, **report, **(extra or {})}, indent=2
                )
            )
        finally:
            db.close()


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run without -O so validation stays enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--paced",
        action="store_true",
        help="Run 30 waves across 5 kitchens with customer SSE streams",
    )
    group.add_argument(
        "--stress",
        action="store_true",
        help="Run 1000 tracked deliveries with 500 riders locally",
    )
    args = parser.parse_args()
    asyncio.run(
        benchmark(n=1000 if args.stress else 300, paced=args.paced or args.stress)
    )
