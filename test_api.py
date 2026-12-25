import os, secrets, tempfile, time, json, hmac, unittest, asyncio
from concurrent.futures import ThreadPoolExecutor
from fastapi.testclient import TestClient

os.environ.update(
    DB_PATH=tempfile.mktemp(),
    JWT_SECRET=secrets.token_hex(32),
    WEBHOOK_SECRET="test",
    ENABLE_EVAL="true",
)
from main import app, db, transaction, token

point = dict(lat=12, lng=77)


def headers(a):
    return {"Authorization": "Bearer " + a["token"]}


class API(unittest.TestCase):
    def setUp(self):
        self.c = TestClient(app).__enter__()
        with transaction():
            db.execute("update actors set seen=0")
        a = self.c.post(
            "/api/eval/actors",
            json=dict(
                riders=2, customers=2, restaurants=1, near=point, rider_capacity=1
            ),
        ).json()
        self.r, self.s = a["riders"]
        self.shop = a["restaurants"][0]
        self.b, self.other = a["customers"]
        self.ping(self.r, 12)
        self.ping(self.s, 12.01)

    def tearDown(self):
        self.c.__exit__(None, None, None)

    def ping(self, r, x):
        assert self.c.post(
            "/api/riders/" + r["id"] + "/location",
            headers=headers(r),
            json=dict(lat=x, lng=77),
        ).is_success

    def create(self, key="a", amount=10):
        return self.c.post(
            "/api/orders",
            headers={**headers(self.b), "Idempotency-Key": key},
            json=dict(restaurant_id=self.shop["id"], total=amount),
        )

    def pay(self, id, t=None, secret=b"test", amount=10):
        raw = json.dumps(
            dict(id=id, type="payment.succeeded", data=dict(order_id=id, amount=amount))
        ).encode()
        t = str(t or int(time.time()))
        sig = hmac.digest(secret, t.encode() + b"." + raw, "sha256").hex()
        return self.c.post(
            "/api/payments/webhook",
            content=raw,
            headers={"X-Signature": f"t={t},v1={sig}"},
        ).status_code

    def status(self, id, s, a=None):
        return self.c.post(
            "/api/orders/" + id + "/status",
            headers=headers(a or self.shop),
            json=dict(status=s),
        ).status_code

    def ready(self, key):
        id = self.create(key).json()["id"]
        assert (
            self.pay(id)
            == self.status(id, "ACCEPTED")
            == self.status(id, "READY")
            == 200
        )
        return id

    def offer(self, r):
        for _ in range(100):
            rows = self.c.get(
                "/api/riders/" + r["id"] + "/offers", headers=headers(r)
            ).json()["offers"]
            if rows:
                return rows[0]
            time.sleep(0.03)
        self.fail("No offer")

    def accept(self, r, f):
        return self.c.post(
            "/api/riders/" + r["id"] + "/offers/" + f["offer_id"] + "/accept",
            headers=headers(r),
        ).status_code

    def test_payment_roles_and_keys(self):
        with ThreadPoolExecutor(8) as pool:
            ids = {v.json()["id"] for v in pool.map(lambda _: self.create(), range(16))}
        assert len(ids) == 1
        id = ids.pop()
        assert self.create(amount=11).status_code == 409
        assert self.status(id, "ACCEPTED") == 409
        assert (
            self.pay(id, secret=b"wrong") == self.pay(id, int(time.time()) - 600) == 401
        )
        assert self.pay(id, amount=11) == 422
        assert self.pay(id) == 200 and self.pay(id) == 409
        assert self.status(id, "READY") == 409
        assert self.status(id, "ACCEPTED", self.b) == 403
        assert (
            self.c.get("/api/orders/" + id, headers=headers(self.other)).status_code
            == 403
        )
        assert self.status(id, "CANCELLED", self.b) == 200

    def test_race(self):
        ids = [self.ready(str(i)) for i in range(4)]
        f = self.offer(self.r)
        with ThreadPoolExecutor(16) as pool:
            results = list(pool.map(lambda _: self.accept(self.r, f), range(32)))
        assert results.count(200) == 1 and results.count(409) == 31
        assert self.accept(self.s, f) == 409
        time.sleep(0.25)
        assert (
            db.execute(
                "select count(*) from offers where rider_id=?", (self.r["id"],)
            ).fetchone()[0]
            == 0
        )
        id = f["order_id"]
        assert self.status(id, "PICKED_UP", self.r) == 200
        assert self.status(id, "CANCELLED") == 409
        assert self.status(id, "DELIVERED", self.r) == 200
        assert self.offer(self.r)["order_id"] != id

    def test_timeout(self):
        id = self.ready("t")
        f = self.offer(self.r)
        with transaction():
            db.execute("update offers set expires=0 where order_id=?", (id,))
            db.execute("update jobs set due=0 where order_id=?", (id,))
        assert self.accept(self.r, f) == 409
        assert self.accept(self.s, self.offer(self.s)) == 200

    def test_offline_support_tracking(self):
        db.execute(
            "update actors set seen=? where id=?", (time.time() - 61, self.r["id"])
        )
        id = self.ready("x")
        assert self.accept(self.s, self.offer(self.s)) == 200

        def ask(q, a=self.b):
            return self.c.post(
                "/api/support/ask",
                headers=headers(a),
                json=dict(question=q, order_id=id),
            )

        assert ask("why is it late?").json()["intent"] == "delay"
        assert ask("where", self.other).status_code == 403
        first = ask("where is my order?").json()["order"]
        self.ping(self.s, 12)
        assert ask("where").json()["order"]["eta_seconds"] < first["eta_seconds"]
        assert self.status(id, "CANCELLED") == 200
        assert (
            '"CANCELLED"'
            in self.c.get("/api/orders/" + id + "/track", headers=headers(self.b)).text
        )

    def test_route_batch_and_privacy(self):
        db.execute("update actors set capacity=2 where id=?", (self.r["id"],))
        ids = {self.ready(str(i)) for i in range(2)}
        for _ in range(2):
            assert self.accept(self.r, self.offer(self.r)) == 200
        url = "/api/riders/" + self.r["id"] + "/route"
        assert self.c.get(url, headers=headers(self.s)).status_code == 403
        route = self.c.get(url, headers=headers(self.r)).json()
        assert route["batched"]
        assert [s["kind"] for s in route["stops"]] == [
            "pickup",
            "pickup",
            "dropoff",
            "dropoff",
        ]
        assert {s["order_id"] for s in route["stops"]} == ids
        assert self.status(ids.pop(), "CANCELLED") == 200
        assert len(self.c.get(url, headers=headers(self.r)).json()["stops"]) == 2

    def test_surge_and_admin(self):
        self.ping(self.r, 12.06)
        self.ping(self.s, 12.09)
        url = "/api/admin/dispatch"
        admin = {"token": token("ops", "admin")}
        assert self.c.get(url, headers=headers(self.r)).status_code == 403
        ids = [self.ready(str(i)) for i in range(4)]
        time.sleep(0.2)
        assert not self.c.get(url, headers=headers(admin)).json()["surge"]
        ids.append(self.ready("surge"))
        f = self.offer(self.r)
        assert f["order_id"] in ids
        assert self.accept(self.r, f) == 200
        for oid in ids:
            assert self.status(oid, "CANCELLED") == 200

    def test_support_dispatch_evidence(self):
        oid = self.ready("evidence")
        self.offer(self.r)
        result = self.c.post(
            "/api/support/ask",
            headers=headers(self.b),
            json=dict(order_id=oid, question="why is it late?"),
        ).json()
        assert result["evidence"]["offer_pending"]
        assert result["delay_reason"] == "DISPATCH"
        assert result["tool_calls"][-1] == "dispatch_facts"

    def test_competing_offers_at_capacity(self):
        db.execute("update actors set capacity=2 where id=?", (self.r["id"],))
        ids = [self.ready(str(i)) for i in range(2)]
        for _ in range(50):
            offers = self.c.get(
                "/api/riders/" + self.r["id"] + "/offers", headers=headers(self.r)
            ).json()["offers"]
            if len(offers) == 2:
                break
            time.sleep(0.03)
        assert len(offers) == 2
        db.execute("update actors set capacity=1 where id=?", (self.r["id"],))
        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(lambda f: self.accept(self.r, f), offers)) == [
                200,
                409,
            ]
        for oid in ids:
            self.status(oid, "CANCELLED")

    def test_stream_push_and_cleanup(self):
        from stream import frames, notify, listeners

        async def run():
            data = {"status": "READY", "location": None}
            stream = frames("sample", time.time() + 60, lambda: dict(data))
            assert "READY" in await anext(stream)
            data.update(status="PICKED_UP")
            notify("sample")
            assert "PICKED_UP" in await asyncio.wait_for(anext(stream), 0.2)
            await stream.aclose()
            assert "sample" not in listeners

        asyncio.run(run())

    def test_validation_and_rate_limit(self):
        import main

        assert self.c.get("/api/orders/x").status_code == 401
        url = "/api/riders/" + self.r["id"] + "/location"
        res = self.c.post(url, headers=headers(self.r), json={"lat": 91, "lng": 1})
        assert res.json()["error"]["code"] == 422
        minute = int(time.time() / 60)
        main.windows[minute] = {self.r["id"]: 3000}
        assert self.c.post(url, headers=headers(self.r), json=point).status_code == 429
        main.windows.clear()
