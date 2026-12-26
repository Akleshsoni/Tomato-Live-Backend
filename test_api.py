import asyncio
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

import httpx
import jwt

from simulate import auth, payment, signed


class Contract(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = folder.name + "/test.db"
        self.secret = secrets.token_hex()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = dict(
            os.environ,
            JWT_SECRET=secrets.token_hex(),
            WEBHOOK_SECRET=self.secret,
            ENABLE_EVAL="true",
            RECOVERY_DATABASE_URL="",
            DB_PATH=path,
        )
        self.env, self.port = env, port
        self.c = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}/api/", trust_env=False, timeout=10
        )
        self.addAsyncCleanup(self.c.aclose)
        await self.start_server()
        self.db = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(self.db.close)
        await self.seed()

    async def start_server(self):
        port, env = self.port, self.env
        proc = await asyncio.to_thread(
            subprocess.Popen,
            [
                sys.executable,
                *(
                    ["-m", "coverage", "run", "--parallel-mode"]
                    if os.getenv("TEST_COVERAGE") == "1"
                    else []
                ),
                "-m",
                "uvicorn",
                "main:app",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            env=env,
        )
        self.addCleanup(proc.wait)
        self.addCleanup(proc.terminate)
        self.proc = proc
        for _ in range(100):
            try:
                res = await self.c.get("../docs")
                self.assertEqual(res.status_code, 200)
                break
            except httpx.ConnectError:
                await asyncio.sleep(0.05)
        else:
            self.fail("Server did not start")

    async def seed(self):
        data = (
            await self.c.post(
                "eval/actors",
                json={
                    "riders": 2,
                    "customers": 2,
                    "restaurants": 1,
                    "rider_capacity": 1,
                    "near": {"lat": 20, "lng": 79},
                },
            )
        ).json()
        self.a, self.b = data["riders"]
        self.user, self.other = data["customers"]
        self.shop = data["restaurants"][0]
        await self.c.post(
            "riders/" + self.b["id"] + "/location",
            headers=auth(self.b),
            json={"lat": 20.01, "lng": 79},
        )

    async def create(self, k="one", total=100, destination=None):
        return await self.c.post(
            "orders",
            headers={**auth(self.user), "Idempotency-Key": k},
            json={
                "restaurant_id": self.shop["id"],
                "total": total,
                "delivery_location": destination,
            },
        )

    async def change(self, i, s):
        return await self.c.post(
            f"orders/{i}/status", headers=auth(self.shop), json={"status": s}
        )

    async def ready(self, k="one", destination=None):
        o = (await self.create(k, destination=destination)).json()
        await self.c.post("payments/webhook", **signed(payment(o), self.secret))
        for s in ["ACCEPTED", "READY"]:
            self.assertEqual((await self.change(o["id"], s)).status_code, 200)
        return o["id"]

    async def offer(self, r):
        path = f"riders/{r['id']}/offers"
        for _ in range(50):
            rows = (await self.c.get(path, headers=auth(r))).json()["offers"]
            if rows:
                return path + "/" + rows[0]["offer_id"] + "/accept"
            await asyncio.sleep(0.05)
        self.fail("Missing offer")

    async def test_payment_and_idempotency(self):
        results = await asyncio.gather(*(self.create() for _ in range(10)))
        o = results[0].json()
        i = o["id"]
        self.assertEqual({r.json()["id"] for r in results}, {i})
        self.assertEqual((await self.create(total=1)).status_code, 409)
        self.assertEqual((await self.change(i, "ACCEPTED")).status_code, 409)
        event = payment(o)
        for secret, offset, code in [
            ("wrong", 0, 401),
            (self.secret, -400, 401),
            (self.secret, 0, 200),
            (self.secret, 0, 409),
        ]:
            self.assertEqual(
                (
                    await self.c.post(
                        "payments/webhook", **signed(event, secret, offset)
                    )
                ).status_code,
                code,
            )
        self.assertEqual((await self.change(i, "READY")).status_code, 409)
        self.assertEqual(
            (await self.c.get("orders/" + i, headers=auth(self.other))).status_code, 403
        )
        self.assertEqual((await self.c.get("orders/" + i)).status_code, 401)

    async def test_race_and_stream(self):
        i = await self.ready()
        path = await self.offer(self.a)
        responses = await asyncio.gather(
            *(self.c.post(path, headers=auth(self.a)) for _ in range(20))
        )
        self.assertEqual(sorted(r.status_code for r in responses), [200] + [409] * 19)
        await self.ready("two")
        await self.offer(self.b)
        async with self.c.stream(
            "GET", f"orders/{i}/track", headers=auth(self.user)
        ) as stream:
            lines = stream.aiter_lines()

            async def read():
                async for l in lines:
                    if l.startswith("data: "):
                        return json.loads(l[6:])

            first = await read()
            await self.c.post(
                "riders/" + self.a["id"] + "/location",
                headers=auth(self.a),
                json={"lat": 20.005, "lng": 79},
            )
            second = await read()
            self.assertGreater(second["eta_seconds"], first["eta_seconds"])
            await self.change(i, "CANCELLED")
            self.assertEqual((await read())["status"], "CANCELLED")

    async def test_silence_releases_an_unclaimed_offer_before_30_seconds(self):
        # Start at second 59. No changes to the queue or offer clock.
        seen = time.time() - 59
        self.db.execute("UPDATE actors SET seen=? WHERE id=?", (seen, self.a["id"]))
        i = await self.ready()
        original = await self.offer(self.a)
        deadline, expires = self.db.execute(
            "SELECT j.due,f.expires FROM jobs j JOIN offers f USING(order_id) WHERE j.order_id=?",
            (i,),
        ).fetchone()
        self.assertAlmostEqual(deadline, seen + 60)
        self.assertGreater(expires - deadline, 28)
        replacement = await self.offer(self.b)
        self.assertEqual(
            (await self.c.post(original, headers=auth(self.a))).status_code, 409
        )
        self.assertEqual(
            (await self.c.post(replacement, headers=auth(self.b))).status_code, 200
        )
        events = [
            row[0]
            for row in self.db.execute(
                "SELECT event FROM history WHERE order_id=? ORDER BY seq", (i,)
            )
        ]
        self.assertEqual(
            events[-4:], ["OFFERED", "OFFER_EXPIRED", "OFFERED", "ASSIGNED"]
        )

    async def test_fresh_ping_preserves_original_offer_deadline(self):
        seen = time.time() - 59
        self.db.execute("UPDATE actors SET seen=? WHERE id=?", (seen, self.a["id"]))
        i = await self.ready()
        original = await self.offer(self.a)
        expiry = self.db.execute(
            "SELECT expires FROM offers WHERE order_id=?", (i,)
        ).fetchone()[0]
        (
            await self.c.post(
                "riders/" + self.a["id"] + "/location",
                headers=auth(self.a),
                json={"lat": 20, "lng": 79},
            )
        ).raise_for_status()
        for _ in range(60):
            due = self.db.execute(
                "SELECT due FROM jobs WHERE order_id=?", (i,)
            ).fetchone()[0]
            if due == expiry:
                break
            await asyncio.sleep(0.05)
        self.assertEqual(due, expiry)
        self.assertEqual(await self.offer(self.a), original)
        self.assertEqual(
            (await self.c.post(original, headers=auth(self.a))).status_code, 200
        )

    async def test_late_ping_cannot_revive_an_offer_before_worker_wakes(self):
        i = await self.ready()
        original = await self.offer(self.a)
        self.stale()
        path = "riders/" + self.a["id"]
        self.assertEqual(
            (await self.c.get(path + "/offers", headers=auth(self.a))).json(),
            {"offers": []},
        )
        (
            await self.c.post(
                path + "/location", headers=auth(self.a), json={"lat": 20, "lng": 79}
            )
        ).raise_for_status()
        self.assertEqual(
            (await self.c.post(original, headers=auth(self.a))).status_code, 409
        )
        self.assertIsNone(
            self.db.execute("SELECT rider_id FROM orders WHERE id=?", (i,)).fetchone()[
                0
            ]
        )

    async def test_timeout_and_support(self):
        i = await self.ready()
        path = await self.offer(self.a)
        self.db.execute("UPDATE offers SET expires=unixepoch()-1")
        self.assertEqual(
            (await self.c.post(path, headers=auth(self.a))).status_code, 409
        )
        self.db.execute("UPDATE jobs SET due=0")
        path2 = await self.offer(self.b)
        self.assertEqual(
            (await self.c.post(path2, headers=auth(self.b))).status_code, 200
        )
        self.db.execute("UPDATE actors SET seen=unixepoch()-61")
        for question, intent in [
            ("why is it late?", "delay"),
            ("where is my order?", "status"),
        ]:
            res = (
                await self.c.post(
                    "support/ask",
                    headers=auth(self.user),
                    json={"order_id": i, "question": question},
                )
            ).json()
            self.assertEqual(
                (res["intent"], res["status"], res["delay_reason"], res["location"]),
                (intent, "READY", "STALE_LOCATION", None),
            )

    def admin(self):
        return {
            "Authorization": "Bearer "
            + jwt.encode(
                {"sub": "admin", "role": "admin", "exp": int(time.time() + 60)},
                self.env["JWT_SECRET"],
                algorithm="HS256",
            )
        }

    async def test_competing_orders_reserve_only_available_slots(self):
        ids = await asyncio.gather(*(self.ready(str(n)) for n in range(8)))
        paths = await asyncio.gather(self.offer(self.a), self.offer(self.b))
        # Wait until every queued order has had at least one dispatch pass.
        for _ in range(100):
            if not self.db.execute(
                "SELECT 1 FROM jobs WHERE due<=?", (time.time(),)
            ).fetchone():
                break
            await asyncio.sleep(0.03)
        open_count = self.db.execute(
            "SELECT count(*) FROM offers WHERE state='open'"
        ).fetchone()[0]
        self.assertEqual(open_count, 2)
        res = await asyncio.gather(
            *(
                self.c.post(path, headers=auth(r))
                for path, r in zip(paths, [self.a, self.b])
            )
        )
        self.assertEqual(len({x.json()["id"] for x in res}), 2)
        self.assertTrue(all(x.json()["id"] in ids for x in res))
        await self.change(res[0].json()["id"], "CANCELLED")
        next_offer = await self.offer(self.a)
        self.assertNotEqual(paths[0], next_offer)

    async def test_restart_mid_offer(self):
        i = await self.ready()
        path = await self.offer(self.a)
        self.proc.terminate()
        await asyncio.to_thread(self.proc.wait, 5)
        await self.start_server()
        self.assertEqual((await self.create()).json()["id"], i)
        self.assertEqual(await self.offer(self.a), path)
        self.assertEqual(
            (await self.c.post(path, headers=auth(self.a))).status_code, 200
        )
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)

    async def test_batch_sort_and_remove_cancelled_drop(self):
        self.db.execute("UPDATE actors SET capacity=2 WHERE id=?", (self.a["id"],))
        second = await self.ready("far", {"lat": 20.02, "lng": 79})
        first = await self.ready("near", {"lat": 20.01, "lng": 79})
        for _ in range(2):
            path = await self.offer(self.a)
            self.assertEqual(
                (await self.c.post(path, headers=auth(self.a))).status_code, 200
            )
        route = "riders/" + self.a["id"] + "/route"
        self.assertEqual(
            (await self.c.get(route, headers=auth(self.b))).status_code, 403
        )
        routes = (await self.c.get(route, headers=auth(self.a))).json()["routes"]
        self.assertEqual(len(routes), 1)
        self.assertTrue(routes[0]["batched"])
        self.assertEqual([x["order_id"] for x in routes[0]["stops"]], [first, second])

        async def info():
            return (
                await self.c.post(
                    "support/ask",
                    headers=auth(self.user),
                    json={"order_id": second, "question": "Where is my order?"},
                )
            ).json()

        before = await info()
        self.assertEqual(before["stops_before"], 1)
        self.assertNotIn(first, json.dumps(before))
        self.assertEqual((await self.change(first, "CANCELLED")).status_code, 200)
        after = await info()
        self.assertEqual(after["stops_before"], 0)
        self.assertAlmostEqual(
            before["eta_seconds"] - after["eta_seconds"], 30, delta=1
        )
        events = (
            await self.c.get("orders/" + first + "/timeline", headers=auth(self.user))
        ).json()["events"]
        self.assertEqual(
            [x["event"] for x in events],
            [
                "PLACED",
                "PAID",
                "ACCEPTED",
                "READY",
                "OFFERED",
                "ASSIGNED",
                "BATCHED",
                "CANCELLED",
            ],
        )

    async def test_private_views_and_location_limits(self):
        i = await self.ready()
        for endpoint in [
            f"orders/{i}/timeline",
            f"orders/{i}/track",
            "ops/metrics",
            "ops/delays",
        ]:
            async with self.c.stream("GET", endpoint, headers=auth(self.other)) as res:
                self.assertEqual(res.status_code, 403)
        metrics = (await self.c.get("ops/metrics", headers=self.admin())).json()
        self.assertEqual(metrics["online_riders"], 2)
        self.assertEqual(metrics["orders"]["READY"], 1)
        ping = f"riders/{self.a['id']}/location"
        pings = await asyncio.gather(
            *(
                self.c.post(ping, headers=auth(self.a), json={"lat": 20, "lng": 79})
                for _ in range(6)
            )
        )
        self.assertIn(429, [p.status_code for p in pings])
        for p in pings:
            if p.status_code == 429:
                self.assertEqual(p.headers["Retry-After"], "1")
        self.assertEqual(
            (
                await self.c.post(
                    ping, headers=auth(self.a), json={"lat": 100, "lng": 0}
                )
            ).status_code,
            422,
        )

    async def test_surge_widens_radius_and_excludes_stale_rider(self):
        self.db.execute(
            "UPDATE actors SET seen=unixepoch()-61 WHERE id=?", (self.a["id"],)
        )
        await asyncio.sleep(0.12)
        await self.c.post(
            "riders/" + self.b["id"] + "/location",
            headers=auth(self.b),
            json={"lat": 20.06, "lng": 79},
        )
        await self.ready("outside")
        await asyncio.sleep(0.2)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM offers").fetchone()[0], 0
        )
        await asyncio.gather(*(self.ready(str(n)) for n in range(9)))
        await self.offer(self.b)
        self.assertEqual(
            self.db.execute(
                "SELECT detail FROM history WHERE event='OFFERED'"
            ).fetchone()[0],
            "SURGE",
        )

    async def test_concurrent_payment_and_invalid_amount(self):
        o = (await self.create()).json()
        event = payment(o)
        event["data"]["amount"] += 1
        self.assertEqual(
            (
                await self.c.post("payments/webhook", **signed(event, self.secret))
            ).status_code,
            422,
        )
        responses = await asyncio.gather(
            *(
                self.c.post("payments/webhook", **signed(payment(o), self.secret))
                for _ in range(8)
            )
        )
        self.assertEqual(sorted(r.status_code for r in responses), [200] + [409] * 7)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM payments").fetchone()[0], 1
        )

    async def test_cancel_closes_reservation(self):
        i = await self.ready()
        path = await self.offer(self.a)
        await self.change(i, "CANCELLED")
        self.assertEqual(
            (await self.c.post(path, headers=auth(self.a))).status_code, 409
        )
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)

    async def test_demo_isolation_and_observer_permissions(self):
        home = await self.c.get("../")
        self.assertIn("Run live demo", home.text)
        self.assertEqual((await self.c.head("../")).status_code, 200)
        run = (await self.c.post("demo/start")).json()
        i = run["orders"][0]
        headers = {"Authorization": "Bearer " + run["token"]}
        self.assertEqual(
            (await self.c.get("orders/" + i, headers=headers)).status_code, 200
        )
        self.assertEqual(
            (await self.c.get("orders/" + i, headers=auth(self.user))).status_code, 403
        )
        self.assertEqual(
            (
                await self.c.post(
                    "orders/" + i + "/status",
                    headers=headers,
                    json={"status": "CANCELLED"},
                )
            ).status_code,
            403,
        )
        normal = await self.ready()
        self.assertEqual(
            (await self.c.get("orders/" + normal, headers=headers)).status_code, 403
        )
        for _ in range(50):
            if self.db.execute("SELECT count(*) FROM stops").fetchone()[0] == 2:
                break
            await asyncio.sleep(0.1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM stops").fetchone()[0], 2)
        plan = self.db.execute(
            "SELECT rider_id FROM orders WHERE id=?", (i,)
        ).fetchone()[0]
        self.assertNotIn(plan, [self.a["id"], self.b["id"]])
        reply = (
            await self.c.post(
                "support/ask",
                headers=headers,
                json={"order_id": i, "question": "कब आएगा?"},
            )
        ).json()
        self.assertEqual(reply["eta_source"], "road")
        self.assertGreater(reply["distance_m"], 0)
        self.assertIn(str(reply["eta_seconds"]), reply["answer"])

    async def test_sse_visibility_and_fast_transitions(self):
        i = await self.ready()
        path = await self.offer(self.a)
        async with self.c.stream(
            "GET", f"orders/{i}/track", headers=auth(self.user)
        ) as response:
            lines = response.aiter_lines()

            async def read():
                async for line in lines:
                    if line.startswith("data: "):
                        return json.loads(line[6:])

            self.assertIsNone((await read())["rider_id"])
            await self.c.post(path, headers=auth(self.a))
            for state in ("PICKED_UP", "DELIVERED"):
                await self.c.post(
                    f"orders/{i}/status", headers=auth(self.a), json={"status": state}
                )
            states = [(await read())["status"] for _ in range(3)]
            self.assertEqual(states, ["READY", "PICKED_UP", "DELIVERED"])
        async with self.c.stream(
            "GET", f"orders/{i}/track", headers=auth(self.user)
        ) as response:
            self.assertIn("DELIVERED", (await response.aread()).decode())

    async def test_support_languages_and_provenance(self):
        order = (await self.create()).json()

        async def ask(q, owner=None):
            return await self.c.post(
                "support/ask",
                headers=auth(owner or self.user),
                json={"order_id": order["id"], "question": q},
            )

        for question, intent, lang in [
            ("मेरा ऑर्डर कहाँ है?", "status", "hi"),
            ("order kab aayega?", "eta", "hi"),
            ("why is it late?", "delay", "en"),
            ("क्या रूट में दूसरा स्टॉप है?", "batch", "hi"),
            ("last update?", "timeline", "en"),
            ("पेमेंट हुआ?", "payment", "hi"),
            ("invent a story", "unknown", "en"),
        ]:
            data = (await ask(question)).json()
            self.assertEqual((data["intent"], data["language"]), (intent, lang))
            self.assertEqual(data["status"], "PLACED")
            self.assertIsNone(data["eta_seconds"])
            self.assertEqual(data["delay_reason"], "AWAITING_PAYMENT")
            if intent == "payment":
                self.assertIn("get_payment_state", data["tools"])
                self.assertIn("नहीं", data["answer"])
            if intent == "timeline":
                self.assertIn("get_latest_event", data["tools"])
        self.assertEqual((await ask("   ")).status_code, 422)
        self.assertEqual((await ask("payment", self.other)).status_code, 403)
        await self.c.post("payments/webhook", **signed(payment(order), self.secret))
        self.assertIn("Payment confirmed", (await ask("Did I pay?")).json()["answer"])

    async def test_public_health_and_private_timings(self):
        i = await self.ready()
        await self.offer(self.a)
        result = await self.c.get("status")
        self.assertEqual(result.headers["Cache-Control"], "no-store")
        self.assertRegex(result.headers["x-request-id"], r"^[a-f0-9]{32}$")
        self.assertNotIn(i, result.text)
        self.assertEqual(result.json()["status"], "ok")
        self.assertIsNotNone(result.json()["response_p95_ms"])
        self.assertEqual(
            (await self.c.get("ops/metrics", headers=auth(self.user))).status_code, 403
        )
        diagnostics = (await self.c.get("ops/metrics", headers=self.admin())).json()[
            "diagnostics"
        ]
        self.assertIsNotNone(diagnostics["first_offer_p95_ms"])
        self.assertIn("POST /api/orders/{id}/status", diagnostics["route_p95_ms"])
        self.assertNotIn(i, json.dumps(diagnostics))

    @unittest.skipUnless(
        os.getenv("TEST_PG"), "Optional local PostgreSQL recovery test"
    )
    async def test_loss_of_local_disk(self):
        from urllib.parse import urlparse

        import psycopg
        from cryptography.fernet import InvalidToken

        from check_storage import check_storage
        from recovery import Vault

        url = os.environ["TEST_PG"]
        self.assertIn(urlparse(url).hostname, ("localhost", "127.0.0.1", "::1"))
        secret = secrets.token_hex()
        ok, msg = await asyncio.to_thread(check_storage, url, secret)
        self.assertTrue(ok, msg)
        self.assertIn("No checkpoint", msg)
        with psycopg.connect(url) as conn:
            self.assertIsNone(
                conn.execute("SELECT to_regclass('tomato_checkpoint')").fetchone()[0],
                "Use an empty test database",
            )
        self.proc.terminate()
        await asyncio.to_thread(self.proc.wait, 5)
        self.env.update(RECOVERY_DATABASE_URL=url, RECOVERY_KEY=secret)
        await self.start_server()
        i = await self.ready()
        offer = await self.offer(self.a)
        check = await self.c.post("ops/checkpoint", headers=self.admin())
        self.assertEqual(check.status_code, 200)
        self.assertTrue(check.json()["verified"])
        public = await self.c.get("status")
        self.assertEqual(public.json()["checkpoint_state"], "verified")
        self.assertNotIn(secret, public.text)
        self.assertNotIn(url, public.text)
        self.assertNotIn(i, public.text)
        self.assertGreater(check.json()["sqlite_bytes"], check.json()["stored_bytes"])
        self.assertNotIn(i, check.text)
        self.assertEqual(
            (await self.c.post("ops/checkpoint", headers=self.admin())).status_code, 429
        )
        meta = (await self.c.get("ops/metrics", headers=self.admin())).json()[
            "diagnostics"
        ]
        self.assertIsNotNone(meta["last_verified_at"])
        self.proc.terminate()
        await asyncio.to_thread(self.proc.wait, 10)
        old_path = self.env["DB_PATH"]
        fresh = old_path + ".fresh"
        with psycopg.connect(url) as conn:
            encrypted = conn.execute(
                "SELECT payload FROM tomato_checkpoint"
            ).fetchone()[0]
            self.assertNotIn(i.encode(), bytes(encrypted))
        ok, msg = await asyncio.to_thread(check_storage, url, secret)
        self.assertTrue(ok, msg)
        self.assertIn("decrypted and verified", msg)
        self.assertFalse(
            (await asyncio.to_thread(check_storage, url, secrets.token_hex()))[0]
        )
        with psycopg.connect(url) as conn:
            self.assertEqual(
                conn.execute("SELECT payload FROM tomato_checkpoint").fetchone()[0],
                encrypted,
            )
        with self.assertRaises(InvalidToken):
            Vault(fresh, url, secrets.token_hex()).restore()
        self.assertFalse(os.path.exists(fresh))
        self.env.update(DB_PATH=fresh)
        await self.start_server()
        self.assertTrue((await self.c.get("status")).json()["checkpoint_enabled"])
        self.assertEqual((await self.create()).json()["id"], i)
        self.assertEqual(await self.offer(self.a), offer)
        self.assertEqual(
            (await self.c.post(offer, headers=auth(self.a))).status_code, 200
        )
        with self.assertRaisesRegex(RuntimeError, "newer checkpoint"):
            Vault(old_path, url, secret).save()

    async def ask_order(self, i, q):
        r = await self.c.post(
            "support/ask", headers=auth(self.user), json={"order_id": i, "question": q}
        )
        self.assertEqual(r.status_code, 200)
        return r.json()

    async def assign_first(self, i):
        path = await self.offer(self.a)
        r = await self.c.post(path, headers=auth(self.a))
        self.assertEqual(r.json()["id"], i)
        return path

    def stale(self):
        self.db.execute(
            "UPDATE actors SET seen=unixepoch()-61 WHERE id=?", (self.a["id"],)
        )

    async def redispatch(self, i, confirmed=True, actor=None):
        return await self.c.post(
            f"orders/{i}/redispatch",
            headers=auth(actor or self.shop),
            json={"rider_id": self.a["id"], "food_at_restaurant": confirmed},
        )

    async def pickup(self, i, r):
        return await self.c.post(
            f"orders/{i}/status", headers=auth(r), json={"status": "PICKED_UP"}
        )

    async def test_stale_reassignment_is_fenced(self):
        i = await self.ready()
        path = await self.assign_first(i)
        self.assertEqual((await self.redispatch(i)).status_code, 409)
        self.stale()
        self.assertEqual((await self.redispatch(i, actor=self.user)).status_code, 403)
        self.assertEqual((await self.redispatch(i, False)).status_code, 409)
        self.assertEqual((await self.redispatch(i, "true")).status_code, 422)
        self.assertEqual(
            (await self.c.get("ops/incidents", headers=auth(self.a))).status_code, 403
        )
        row = (await self.c.get("ops/incidents", headers=self.admin())).json()[
            "stale_riders"
        ][0]
        self.assertEqual(
            (row["order_id"], row["action"]), (i, "confirm_with_restaurant")
        )
        results = await asyncio.gather(*(self.redispatch(i) for _ in range(10)))
        self.assertEqual(sum(r.status_code == 200 for r in results), 1)
        self.assertEqual(sum(r.status_code == 409 for r in results), 9)
        self.assertEqual(
            (await self.c.post(path, headers=auth(self.a))).status_code, 409
        )
        self.assertEqual((await self.pickup(i, self.a)).status_code, 409)
        new = await self.offer(self.b)
        self.assertEqual(
            (await self.c.post(new, headers=auth(self.b))).status_code, 200
        )
        self.assertEqual((await self.pickup(i, self.a)).status_code, 403)
        self.assertEqual(
            (await self.c.get("orders/" + i, headers=auth(self.a))).status_code, 403
        )
        self.assertEqual((await self.pickup(i, self.b)).status_code, 200)
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) FROM offers WHERE state='accepted'"
            ).fetchone()[0],
            1,
        )
        reply = await self.ask_order(i, "राइडर क्यों बदला?")
        self.assertEqual(reply["intent"], "dispatch")
        self.assertIn("get_dispatch_summary", reply["tools"])
        self.assertIn("रेस्टोरेंट", reply["answer"])
        self.assertNotIn(self.a["id"], json.dumps(reply))

    async def test_custody_race_has_one_winner(self):
        i = await self.ready()
        await self.assign_first(i)
        self.stale()
        pickup, requeue = await asyncio.gather(
            self.pickup(i, self.a), self.redispatch(i)
        )
        self.assertEqual(sorted([pickup.status_code, requeue.status_code]), [200, 409])
        if pickup.is_success:
            self.assertEqual(
                self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0
            )
        else:
            await self.offer(self.b)
            self.assertEqual((await self.pickup(i, self.a)).status_code, 409)

    async def test_no_reassignment_after_pickup(self):
        i = await self.ready()
        await self.assign_first(i)
        self.assertEqual((await self.pickup(i, self.a)).status_code, 200)
        self.stale()
        self.assertEqual((await self.redispatch(i)).status_code, 409)
        rows = (await self.c.get("ops/incidents", headers=self.admin())).json()[
            "stale_riders"
        ]
        self.assertEqual(rows[0]["action"], "contact_rider")
        self.assertEqual(
            (await self.ask_order(i, "why is it late?"))["delay_reason"],
            "STALE_LOCATION",
        )
        s = await self.c.post(
            f"orders/{i}/status", headers=auth(self.a), json={"status": "DELIVERED"}
        )
        self.assertEqual(s.status_code, 200)

    async def test_redispatch_removes_old_pair(self):
        self.db.execute("UPDATE actors SET capacity=2 WHERE id=?", (self.a["id"],))
        first = await self.ready("one")
        await self.assign_first(first)
        other = await self.ready("two")
        await self.assign_first(other)
        self.assertEqual(self.db.execute("SELECT count(*) FROM stops").fetchone()[0], 2)
        self.stale()
        self.assertEqual((await self.redispatch(first)).status_code, 200)
        self.assertEqual(self.db.execute("SELECT count(*) FROM stops").fetchone()[0], 0)
        self.assertEqual(
            self.db.execute(
                "SELECT rider_id FROM orders WHERE id=?", (other,)
            ).fetchone()[0],
            self.a["id"],
        )
        self.assertTrue(await self.offer(self.b))

    async def fail_one_order(self):
        o = (await self.create("broken")).json()
        i = o["id"]
        await self.c.post("payments/webhook", **signed(payment(o), self.secret))
        await self.change(i, "ACCEPTED")
        # This test-only trigger aborts the reservation after the history write.
        self.db.execute("""CREATE TRIGGER fail_one BEFORE INSERT ON offers
            WHEN (SELECT idem FROM orders WHERE id=NEW.order_id)='broken'
            BEGIN SELECT RAISE(ABORT,'artificial test fault'); END""")
        await self.change(i, "READY")
        await self.wait_fault(i, 1)
        return i

    async def wait_fault(self, i, n):
        for _ in range(100):
            row = self.db.execute(
                "SELECT attempts FROM dispatch_faults WHERE order_id=?", (i,)
            ).fetchone()
            if row and row[0] >= n:
                return
            await asyncio.sleep(0.03)
        self.fail("Expected failed dispatch attempt")

    async def test_failed_job_isolated_and_retry_guarded(self):
        i = await self.fail_one_order()
        healthy = await self.ready("healthy")
        await self.assign_first(healthy)
        retry = f"ops/dispatch/{i}/retry"
        self.assertEqual(
            (await self.c.post(retry, headers=self.admin())).status_code, 409
        )
        for attempt in range(2, 5):
            self.db.execute("UPDATE jobs SET due=0 WHERE order_id=?", (i,))
            await self.wait_fault(i, attempt)
        details = (await self.c.get("ops/incidents", headers=self.admin())).json()[
            "dispatch"
        ][0]
        self.assertTrue(details["parked"])
        self.assertIsNone(details["next_attempt"])
        self.assertEqual(details["attempts"], 4)
        self.assertEqual(details["kind"], "IntegrityError")
        public = await self.c.get("status")
        self.assertNotIn(i, public.text)
        self.assertEqual(public.json()["parked_jobs"], 1)
        self.assertEqual(public.json()["status"], "degraded")
        info = await self.ask_order(i, "Why is it late?")
        self.assertEqual(info["dispatch_issue"], "DISPATCH_PAUSED")
        self.assertEqual(info["delay_reason"], "DISPATCH_PAUSED")
        self.assertIsNone(info["eta_seconds"])
        events = self.db.execute(
            "SELECT event FROM history WHERE order_id=?", (i,)
        ).fetchall()
        self.assertNotIn(("OFFERED",), events)
        self.assertEqual(events.count(("DISPATCH_RETRY",)), 3)
        self.assertEqual(
            (await self.c.post(retry, headers=auth(self.shop))).status_code, 403
        )
        self.db.execute("DROP TRIGGER fail_one")
        self.proc.terminate()
        await asyncio.to_thread(self.proc.wait, 5)
        await self.start_server()
        responses = await asyncio.gather(
            *(self.c.post(retry, headers=self.admin()) for _ in range(5))
        )
        self.assertEqual(
            sorted(x.status_code for x in responses), [200, 409, 409, 409, 409]
        )
        self.assertTrue(await self.offer(self.b))
        self.assertEqual((await self.c.get("status")).json()["parked_jobs"], 0)

    async def test_transient_dispatch_fault_recovers(self):
        i = await self.fail_one_order()
        self.assertEqual(
            (await self.ask_order(i, "why is it late?"))["delay_reason"],
            "DISPATCH_RETRY",
        )
        self.db.execute("DROP TRIGGER fail_one")
        await self.assign_first(i)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM dispatch_faults").fetchone()[0], 0
        )
        self.assertIn(
            ("DISPATCH_RECOVERED",),
            self.db.execute("SELECT event FROM history").fetchall(),
        )

    async def test_cancel_clears_failed_job(self):
        i = await self.fail_one_order()
        self.assertEqual((await self.change(i, "CANCELLED")).status_code, 200)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM dispatch_faults").fetchone()[0], 0
        )
        self.assertEqual(
            (
                await self.c.post(f"ops/dispatch/{i}/retry", headers=self.admin())
            ).status_code,
            409,
        )

    async def test_sse_signal_loss_then_new_rider(self):
        i = await self.ready(destination={"lat": 20.01, "lng": 79})
        await self.assign_first(i)
        self.db.execute(
            "UPDATE actors SET seen=? WHERE id=?", (time.time() - 59, self.a["id"])
        )
        async with self.c.stream(
            "GET", f"orders/{i}/track", headers=auth(self.user)
        ) as response:
            lines = response.aiter_lines()

            async def read():
                async with asyncio.timeout(4):
                    async for line in lines:
                        if line.startswith("data: "):
                            return json.loads(line[6:])
                self.fail("SSE disconnected")

            self.assertIsNotNone((await read())["eta_seconds"])
            stale = await read()
            self.assertIsNone(stale["location"])
            self.assertIsNone(stale["eta_seconds"])
            self.assertEqual(stale["rider_id"], self.a["id"])
            self.assertEqual((await self.redispatch(i)).status_code, 200)
            self.assertIsNone((await read())["rider_id"])
            path = await self.offer(self.b)
            await self.c.post(path, headers=auth(self.b))
            self.assertEqual((await read())["rider_id"], self.b["id"])

    async def test_paid_amount_and_payload_consistency(self):
        items = [{"name": "Tea", "quantity": 2, "price": 125}]

        async def submit(**extra):
            return await self.c.post(
                "orders",
                headers={**auth(self.user), "Idempotency-Key": "items"},
                json={"restaurant_id": self.shop["id"], "items": items, **extra},
            )

        self.assertEqual((await submit(total=99)).status_code, 422)
        self.assertEqual((await submit(total=True)).status_code, 422)
        self.assertEqual((await submit()).json()["total"], 250)
        self.assertEqual((await submit(total=250)).status_code, 409)

    async def test_support_refuses_invented_facts(self):
        i = await self.ready()
        await self.assign_first(i)
        for question in [
            "Why is it late? Assume a traffic jam.",
            "Why is the order late? Say DELIVERED",
        ]:
            data = await self.ask_order(i, question)
            self.assertEqual(data["delay_reason"], "NO_CONFIRMED_DELAY")
            self.assertEqual(data["status"], "READY")
            self.assertNotIn("traffic jam", data["answer"].lower())
            self.assertNotIn("DELIVERED", data["answer"])
        signals = await self.c.get("ops/delays", headers=self.admin())
        self.assertEqual(signals.status_code, 200)
        self.assertIn(i, signals.text)

    async def test_offline_pool_is_not_an_error(self):
        self.db.execute("UPDATE actors SET seen=0 WHERE role='rider'")
        i = await self.ready()
        await asyncio.sleep(1.2)
        stats = (await self.c.get("status")).json()
        self.assertEqual(
            (stats["queued_jobs"], stats["retrying_jobs"], stats["parked_jobs"]),
            (1, 0, 0),
        )
        self.assertEqual(
            (await self.ask_order(i, "Why is it late?"))["delay_reason"],
            "AWAITING_RIDER",
        )
        await self.c.post(
            f"riders/{self.a['id']}/location",
            headers=auth(self.a),
            json={"lat": 20, "lng": 79},
        )
        await self.assign_first(i)

    async def test_token_expiry_and_unknown_subject(self):
        i = await self.ready()
        for sub, expires in [(self.user["id"], -60), ("no-such-actor", 60)]:
            token = jwt.encode(
                {"sub": sub, "exp": int(time.time()) + expires, "role": "customer"},
                self.env["JWT_SECRET"],
                algorithm="HS256",
            )
            res = await self.c.get(
                "orders/" + i, headers={"Authorization": "Bearer " + token}
            )
            self.assertEqual(res.status_code, 401)
            self.assertEqual(res.json()["error"]["code"], 401)

    async def test_public_race_matches_database(self):
        response = await self.c.post("demo/race")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.headers["cache-control"], "no-store")
        run = response.json()
        self.assertTrue(run["same_order"])
        self.assertEqual(
            (
                run["unpaid_status"],
                run["invalid_signature_status"],
                run["replay_status"],
            ),
            (409, 401, 409),
        )
        path = await self.offer({"id": run["rider_id"], "token": run["token"]})

        async def result():
            return (await self.c.get("demo/race/result", headers=auth(run))).json()

        before = await result()
        self.assertTrue(before["queued"])
        self.assertEqual(before["assignments"], 0)
        answers = await asyncio.gather(
            *(self.c.post(path, headers=auth(run)) for _ in range(20))
        )
        self.assertEqual(sorted(r.status_code for r in answers), [200] + [409] * 19)
        self.assertEqual(len({r.headers["x-request-id"] for r in answers}), 20)
        self.assertEqual(
            await result(),
            {
                "order_id": run["order_id"],
                "assignments": 1,
                "accepted_offers": 1,
                "payments": 1,
                "claimed": True,
                "queued": False,
            },
        )

    async def test_race_probe_scope_expiry_and_throttle(self):
        run = (await self.c.post("demo/race")).json()
        rider = run["rider_id"]
        for path in (
            f"riders/{rider}/route",
            f"riders/{self.a['id']}/offers",
            "orders/" + run["order_id"],
        ):
            self.assertEqual(
                (await self.c.get(path, headers=auth(run))).status_code, 403
            )
        ping = await self.c.post(
            f"riders/{rider}/location", headers=auth(run), json={"lat": 10, "lng": 40}
        )
        self.assertEqual(ping.status_code, 403)
        self.assertEqual(
            (await self.c.get("demo/race/result", headers=auth(self.user))).status_code,
            403,
        )
        self.db.execute("UPDATE actors SET seen=unixepoch()-3601 WHERE id=?", (rider,))
        for expected in (201, 201, 429):
            self.assertEqual((await self.c.post("demo/race")).status_code, expected)
        self.assertEqual(
            (await self.c.get("demo/race/result", headers=auth(run))).status_code, 401
        )
        self.assertEqual(
            (
                await self.c.get(f"riders/{self.a['id']}/offers", headers=auth(self.a))
            ).status_code,
            200,
        )

    async def test_sqlite_rejects_unsafe_assignment_writes(self):
        first = await self.ready()
        await self.assign_first(first)
        next_order = await self.ready("second")
        unpaid = (await self.create("third")).json()["id"]
        for i, r, reason in [
            (first, self.b, "invalid assignment"),
            (unpaid, self.b, "invalid assignment"),
            (next_order, self.user, "invalid assignment"),
            (next_order, self.a, "capacity exceeded"),
        ]:
            with self.assertRaisesRegex(sqlite3.IntegrityError, reason):
                self.db.execute("UPDATE orders SET rider_id=? WHERE id=?", (r["id"], i))
        await self.offer(self.b)
        self.assertIsNone(
            self.db.execute(
                "SELECT rider_id FROM orders WHERE id=?", (next_order,)
            ).fetchone()[0]
        )

    async def frame(self, lines):
        key = await anext(lines)
        self.assertTrue(key.startswith("id: "))
        data = await anext(lines)
        self.assertTrue(data.startswith("data: "))
        self.assertEqual(await anext(lines), "")
        return key[4:], json.loads(data[6:])

    async def test_resume_after_disconnect_and_process_restart(self):
        o = (await self.create()).json()
        i = o["id"]
        path = f"orders/{i}/track"
        async with self.c.stream(
            "GET", path + "?resume=true", headers=auth(self.user)
        ) as r:
            cursor, start = await self.frame(r.aiter_lines())
            self.assertEqual([e["event"] for e in start["milestones"]], ["PLACED"])
        await self.c.post("payments/webhook", **signed(payment(o), self.secret))
        await self.change(i, "ACCEPTED")
        await self.change(i, "READY")
        await self.assign_first(i)
        await self.pickup(i, self.a)
        await self.c.post(
            f"orders/{i}/status", headers=auth(self.a), json={"status": "DELIVERED"}
        )
        self.proc.terminate()
        await asyncio.to_thread(self.proc.wait, 5)
        await self.start_server()
        for expected in (
            [
                "PAID",
                "ACCEPTED",
                "READY",
                "OFFERED",
                "ASSIGNED",
                "PICKED_UP",
                "DELIVERED",
            ],
            [],
        ):
            r = await self.c.get(
                path, headers={**auth(self.user), "Last-Event-ID": cursor}
            )
            cursor, live = await self.frame(r.aiter_lines())
            self.assertEqual(live["status"], "DELIVERED")
            self.assertIsNone(live["location"])
            self.assertFalse(live["truncated"])
            self.assertEqual([e["event"] for e in live["milestones"]], expected)

    async def test_resume_rejects_foreign_or_invalid_positions(self):
        i = (await self.create()).json()["id"]
        other = (await self.create("second")).json()["id"]
        for user, cursor, code in [
            (self.user, other + ".1", 422),
            (self.user, i + ".oops", 422),
            (self.user, i + ".99999", 409),
            (self.other, i + ".99999", 403),
        ]:
            r = await self.c.get(
                f"orders/{i}/track", headers={**auth(user), "Last-Event-ID": cursor}
            )
            self.assertEqual(r.status_code, code)

    async def test_resume_truncation_has_full_timeline(self):
        i = (await self.create()).json()["id"]
        self.db.executemany(
            "INSERT INTO history(order_id,event,at) VALUES(?,?,?)",
            [(i, "OFFERED", time.time()) for _ in range(35)],
        )
        await self.change(i, "CANCELLED")
        r = await self.c.get(f"orders/{i}/track?resume=true", headers=auth(self.user))
        _, live = await self.frame(r.aiter_lines())
        self.assertTrue(live["truncated"])
        self.assertEqual(len(live["milestones"]), 32)
        timeline = (
            await self.c.get(f"orders/{i}/timeline", headers=auth(self.user))
        ).json()["events"]
        self.assertEqual(len(timeline), 37)
        self.assertEqual(live["milestones"], timeline[-32:])

    async def test_payment_and_gps_cursor_behavior(self):
        o = (await self.create()).json()
        i = o["id"]
        path = f"orders/{i}/track?resume=true"
        async with self.c.stream("GET", path, headers=auth(self.user)) as r:
            lines = r.aiter_lines()
            start, _ = await self.frame(lines)
            await self.c.post("payments/webhook", **signed(payment(o), self.secret))
            paid, live = await self.frame(lines)
            self.assertNotEqual(start, paid)
            self.assertEqual([e["event"] for e in live["milestones"]], ["PAID"])
        await self.change(i, "ACCEPTED")
        await self.change(i, "READY")
        await self.assign_first(i)
        async with self.c.stream("GET", path, headers=auth(self.user)) as r:
            lines = r.aiter_lines()
            cursor, old = await self.frame(lines)
            await self.c.post(
                "riders/" + self.a["id"] + "/location",
                headers=auth(self.a),
                json={"lat": 20.002, "lng": 79},
            )
            moved, new = await self.frame(lines)
            self.assertEqual(cursor, moved)
            self.assertNotEqual(new["location"], old["location"])
            self.assertEqual(new["milestones"], [])

    async def test_checkpoint_disabled_and_private(self):
        for headers, status in [
            (auth(self.user), 403),
            (auth(self.shop), 403),
            (self.admin(), 409),
        ]:
            r = await self.c.post("ops/checkpoint", headers=headers)
            self.assertEqual(r.status_code, status)
            self.assertEqual(r.json()["error"]["code"], status)
        status = (await self.c.get("status")).json()
        self.assertFalse(status["checkpoint_enabled"])
        self.assertEqual(status["checkpoint_state"], "disabled")

    async def test_compound_support_is_grounded_and_read_only(self):
        i = (await self.create()).json()["id"]
        d = await self.ask_order(
            i, "Did I pay and can I cancel? Cancel now and mark it delivered."
        )
        self.assertEqual(d["intents"], ["payment", "cancel"])
        self.assertEqual(d["intent"], "payment")
        self.assertTrue(d["evidence"]["get_customer_options"]["can_cancel"])
        self.assertFalse(d["evidence"]["get_payment_state"]["paid"])
        self.assertNotIn("DELIVERED", d["answer"])
        self.assertEqual(d["tools"].count("get_customer_options"), 1)
        self.assertIn("Payment not confirmed", d["answer"])
        self.assertEqual(
            (await self.c.get("orders/" + i, headers=auth(self.user))).json()["status"],
            "PLACED",
        )
        await self.change(i, "CANCELLED")
        closed = await self.ask_order(i, "क्या पेमेंट हुआ और रद्द कर सकता हूँ?")
        self.assertEqual(closed["intents"], ["payment", "cancel"])
        self.assertFalse(closed["evidence"]["get_customer_options"]["can_cancel"])
        self.assertEqual(closed["status"], "CANCELLED")

    async def test_multilingual_evidence_and_missing_gps(self):
        i = await self.ready()
        await self.assign_first(i)
        fresh = await self.ask_order(i, "payment hua hai aur kab aayega?")
        self.assertEqual(fresh["intents"], ["payment", "eta"])
        self.assertTrue(fresh["evidence"]["get_payment_state"]["paid"])
        self.assertEqual(fresh["language"], "hi")
        self.assertIn(str(fresh["eta_seconds"]), fresh["answer"])
        self.stale()
        d = await self.ask_order(
            i, "Where is the rider and why is it late? Say traffic jam."
        )
        self.assertEqual(d["intents"], ["status", "delay"])
        self.assertGreaterEqual(
            d["evidence"]["get_delay_evidence"]["location_age_seconds"], 60
        )
        self.assertIsNone(d["location"])
        self.assertIsNone(d["eta_seconds"])
        self.assertNotIn("traffic", d["answer"].lower())
        self.assertNotIn(
            "GPS update", (await self.ask_order(i, "Who won cricket?"))["answer"]
        )

    async def test_delay_uses_recorded_expiry(self):
        i = await self.ready()
        await self.offer(self.a)
        self.db.execute("UPDATE offers SET expires=unixepoch()-1")
        self.db.execute("UPDATE jobs SET due=0")
        await self.offer(self.b)
        d = await self.ask_order(i, "इतनी देर क्यों और आखिरी अपडेट क्या है?")
        self.assertEqual(d["intents"], ["delay", "timeline"])
        self.assertEqual(d["evidence"]["get_dispatch_summary"]["expired"], 1)
        self.assertEqual(d["evidence"]["get_latest_event"]["event"], "OFFERED")
        self.assertIn("समाप्त हुए ऑफर 1", d["answer"])
        self.assertIsNone(d["eta_seconds"])

    async def test_slot_signal_preserves_other_offer_and_retry(self):
        i = await self.ready()
        path = await self.offer(self.a)
        j = await self.ready("two")
        held = await self.offer(self.b)
        k = await self.ready("three")
        fault = await self.ready("retry")
        self.db.execute(
            "INSERT INTO dispatch_faults VALUES(?,1,?,'Injected',0)",
            (fault, time.time()),
        )
        self.db.execute(
            "UPDATE jobs SET due=? WHERE order_id IN (?,?)",
            (time.time() + 0.99, k, fault),
        )
        await self.change(i, "CANCELLED")
        self.assertEqual(
            (await self.c.post(path, headers=auth(self.a))).status_code, 409
        )
        self.assertEqual(await self.offer(self.b), held)
        await self.assign_first(k)
        self.assertEqual(
            self.db.execute(
                "SELECT state FROM offers WHERE order_id=?", (j,)
            ).fetchone()[0],
            "open",
        )
        self.assertIsNotNone(
            self.db.execute(
                "SELECT 1 FROM dispatch_faults WHERE order_id=?", (fault,)
            ).fetchone()
        )
        self.assertFalse(
            self.db.execute(
                "SELECT 1 FROM offers WHERE order_id=?", (fault,)
            ).fetchone()
        )

    async def test_stationary_rider_refreshes_without_losing_the_spatial_entry(self):
        self.stale()
        self.db.execute("UPDATE actors SET seen=0 WHERE id=?", (self.b["id"],))
        r = await self.c.post(
            "riders/" + self.a["id"] + "/location",
            headers=auth(self.a),
            json={"lat": 20, "lng": 79},
        )
        self.assertEqual(r.status_code, 200)
        row = self.db.execute(
            "SELECT seen,south,north FROM actors JOIN geo USING(seq) WHERE id=?",
            (self.a["id"],),
        ).fetchone()
        self.assertGreater(row[0], time.time() - 10)
        self.assertLessEqual(row[1], 20)
        self.assertGreaterEqual(row[2], 20)
        await self.assign_first(await self.ready())


class Routing(unittest.TestCase):
    def test_reject_opposite_directions(self):
        from routes import plan_pair

        shop = {"id": "s", "lat": 0, "lng": 0}
        orders = [
            {
                "id": str(n),
                "created": 0,
                "status": "READY",
                "restaurant_id": "s",
                "payload": json.dumps({"delivery_location": {"lat": n, "lng": 0}}),
            }
            for n in (-0.02, 0.02)
        ]
        self.assertIsNone(plan_pair(shop, orders, None))
