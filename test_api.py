import os, unittest, asyncio, json, tempfile, secrets, subprocess, sys, socket, sqlite3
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
        proc = subprocess.Popen(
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
        self.db = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(self.db.close)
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
                    json=dict(order_id=i, question=question),
                )
            ).json()
            self.assertEqual(
                (res["intent"], res["status"], res["delay_reason"], res["location"]),
                (intent, "READY", "STALE_LOCATION", None),
            )
