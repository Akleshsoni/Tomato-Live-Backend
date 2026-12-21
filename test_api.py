import time, os, unittest, asyncio, json, tempfile, secrets, subprocess, sys, socket, sqlite3
import httpx
from simulate import signed, payment, auth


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
            DB_PATH=path,
        )
        env["DATABASE_URL"] = ""
        if os.getenv("TEST_DATABASE_URL"):
            import psycopg
            from psycopg.conninfo import make_conninfo

            schema = "lab_" + secrets.token_hex(8)
            admin = psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True)
            self.addCleanup(admin.close)
            admin.execute("CREATE SCHEMA " + schema)
            self.addCleanup(admin.execute, "DROP SCHEMA " + schema + " CASCADE")
            env["DATABASE_URL"] = make_conninfo(
                os.environ["TEST_DATABASE_URL"],
                options=f"-c search_path={schema},public",
            )
            self.db = psycopg.connect(env["DATABASE_URL"], autocommit=True)
        else:
            self.db = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.env = env
        self.port = port
        await self.start_server()
        await self.seed()

    async def start_server(self):
        port = self.port
        env = self.env
        self.proc = proc = subprocess.Popen(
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
        self.c = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}/api/", trust_env=False
        )
        self.addAsyncCleanup(self.c.aclose)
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
                json=dict(
                    riders=2,
                    customers=2,
                    restaurants=1,
                    rider_capacity=1,
                    near=dict(lat=20, lng=79),
                ),
            )
        ).json()
        self.a, self.b = data["riders"]
        self.user, self.other = data["customers"]
        self.shop = data["restaurants"][0]
        await self.c.post(
            "riders/" + self.b["id"] + "/location",
            headers=auth(self.b),
            json=dict(lat=20.01, lng=79),
        )

    async def create(self, k="one", total=100):
        return await self.c.post(
            "orders",
            headers={**auth(self.user), "Idempotency-Key": k},
            json=dict(restaurant_id=self.shop["id"], total=total),
        )

    async def change(self, i, s):
        return await self.c.post(
            f"orders/{i}/status", headers=auth(self.shop), json=dict(status=s)
        )

    async def ready(self, k="one"):
        o = (await self.create(k)).json()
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
                json=dict(lat=20.005, lng=79),
            )
            second = await read()
            self.assertGreater(second["eta_seconds"], first["eta_seconds"])
            await self.change(i, "CANCELLED")
            self.assertEqual((await read())["status"], "CANCELLED")

    async def test_timeout_and_support(self):
        i = await self.ready()
        path = await self.offer(self.a)
        self.db.execute(f"UPDATE offers SET expires={time.time()-1}")
        self.assertEqual(
            (await self.c.post(path, headers=auth(self.a))).status_code, 409
        )
        self.db.execute("UPDATE jobs SET due=0")
        path2 = await self.offer(self.b)
        self.assertEqual(
            (await self.c.post(path2, headers=auth(self.b))).status_code, 200
        )
        self.db.execute(f"UPDATE actors SET seen={time.time()-61}")
        for question, intent in [
            ("why is it late?", "delay"),
            ("where is my order?", "status"),
        ]:
            res = (
                await self.c.post(
                    "support/ask",
                    headers=auth(self.user),
                    json=dict(order_id=i, question=question),
                )
            ).json()
            self.assertEqual(
                (res["intent"], res["status"], res["delay_reason"], res["location"]),
                (intent, "READY", "STALE_LOCATION", None),
            )

    async def test_payment_race(self):
        o = (await self.create()).json()
        event = payment(o)
        bad = payment(o)
        bad["data"]["amount"] += 1
        self.assertEqual(
            (
                await self.c.post("payments/webhook", **signed(bad, self.secret))
            ).status_code,
            422,
        )
        results = await asyncio.gather(
            *(
                self.c.post(
                    "payments/webhook",
                    **signed(event if j % 2 else payment(o), self.secret),
                )
                for j in range(20)
            )
        )
        self.assertEqual(sorted(r.status_code for r in results), [200] + [409] * 19)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM payments").fetchone()[0], 1
        )

    async def test_capacity(self):
        await asyncio.gather(*(self.ready(str(j)) for j in range(6)))
        paths = await asyncio.gather(self.offer(self.a), self.offer(self.b))
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) FROM offers WHERE state='open'"
            ).fetchone()[0],
            2,
        )
        results = await asyncio.gather(
            *(
                self.c.post(path, headers=auth(r))
                for path, r in zip(paths, [self.a, self.b])
            )
        )
        self.assertEqual([r.status_code for r in results], [200, 200])
        await asyncio.sleep(0.2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 4)
        self.assertFalse(
            self.db.execute(
                "SELECT rider_id FROM offers WHERE state IN ('open','accepted') GROUP BY rider_id HAVING count(*)>1"
            ).fetchall()
        )

    async def test_restart(self):
        i = await self.ready()
        path = await self.offer(self.a)
        await self.c.aclose()
        self.proc.kill()
        self.proc.wait()
        self.db.execute("DELETE FROM jobs")
        await self.start_server()
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
        self.assertEqual(await self.offer(self.a), path)
        res = await self.c.post(path, headers=auth(self.a))
        self.assertEqual(res.json()["id"], i)
        self.assertTrue(res.json()["paid"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)
