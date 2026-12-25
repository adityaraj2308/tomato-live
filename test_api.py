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
