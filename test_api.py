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

        from recovery import Vault

        url = os.environ["TEST_PG"]
        self.assertIn(urlparse(url).hostname, ("localhost", "127.0.0.1", "::1"))
        with psycopg.connect(url) as conn:
            self.assertIsNone(
                conn.execute("SELECT to_regclass('tomato_checkpoint')").fetchone()[0],
                "Use an empty test database",
            )
        self.proc.terminate()
        await asyncio.to_thread(self.proc.wait, 5)
        secret = secrets.token_hex()
        self.env.update(RECOVERY_DATABASE_URL=url, RECOVERY_KEY=secret)
        await self.start_server()
        i = await self.ready()
        offer = await self.offer(self.a)
        self.proc.terminate()
        await asyncio.to_thread(self.proc.wait, 10)
        old_path = self.env["DB_PATH"]
        fresh = old_path + ".fresh"
        with psycopg.connect(url) as conn:
            encrypted = conn.execute(
                "SELECT payload FROM tomato_checkpoint"
            ).fetchone()[0]
            self.assertNotIn(i.encode(), bytes(encrypted))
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
