import os, secrets, tempfile, time, json, hmac, unittest, asyncio
from concurrent.futures import ThreadPoolExecutor
from fastapi.testclient import TestClient

os.environ.update(
    TOMATO_VAULT="",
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
        from vault import tables
        from store import path

        if path != os.environ["DB_PATH"]:
            raise RuntimeError("Tests require an isolated database")
        with transaction():
            for table in [*tables, "sandbox", "geo"]:
                db.execute("delete from " + table)
        self.c = TestClient(app).__enter__()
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

    def test_dashboard_enabled(self):
        assert "Fleet map" in self.c.get("/").text

    def test_openapi_routes(self):
        assert "/api/orders/{id}/track" in self.c.get("/openapi.json").json()["paths"]

    def test_security_headers(self):
        h = self.c.get("/health").headers
        assert h["x-frame-options"] == "DENY" and len(h["x-request-id"]) == 32

    def test_body_budget(self):
        assert self.c.post("/api/orders", content=b"0" * 65537).status_code == 413

    def test_bad_token(self):
        assert (
            self.c.get(
                "/api/orders/x", headers={"Authorization": "Bearer x"}
            ).status_code
            == 401
        )

    def test_unknown_order(self):
        assert (
            self.c.get("/api/orders/unknown", headers=headers(self.b)).status_code
            == 404
        )

    def test_no_empty_key(self):
        assert self.create(" ").status_code == 422

    def test_order_history(self):
        oid = self.ready("audit")
        r = self.c.get("/api/orders/" + oid + "/history", headers=headers(self.b))
        assert [e["kind"] for e in r.json()["events"]][:4] == [
            "PLACED",
            "PAID",
            "ACCEPTED",
            "READY",
        ]

    def test_private_history(self):
        oid = self.create().json()["id"]
        assert (
            self.c.get(
                "/api/orders/" + oid + "/history", headers=headers(self.other)
            ).status_code
            == 403
        )

    def test_duplicate_payment_parallel(self):
        oid = self.create().json()["id"]
        with ThreadPoolExecutor(6) as pool:
            statuses = list(pool.map(lambda _: self.pay(oid), range(6)))
        assert sorted(statuses) == [200] + [409] * 5

    def test_recovery_before_pickup(self):
        from store import recover

        oid = self.ready("recover")
        assert self.accept(self.r, self.offer(self.r)) == 200
        with transaction():
            db.execute("update actors set seen=0 where id=?", (self.r["id"],))
            recover(db, time.time())
        assert self.status(oid, "PICKED_UP", self.r) == 403
        assert self.accept(self.s, self.offer(self.s)) == 200

    def test_recovery_after_pickup(self):
        from store import recover

        oid = self.ready("hold")
        assert self.accept(self.r, self.offer(self.r)) == 200
        assert self.status(oid, "PICKED_UP", self.r) == 200
        with transaction():
            recover(db, time.time() + 61)
        assert self.status(oid, "DELIVERED", self.r) == 200

    def test_dead_letter_retry(self):
        from store import retry

        oid = self.ready("failed")
        with transaction():
            for _ in range(5):
                retry(db, oid, time.time(), "Synthetic")
            assert not db.execute(
                "select * from jobs where order_id=?", (oid,)
            ).fetchone()
        url = "/api/admin/retry/" + oid
        assert self.c.post(url, headers=headers(self.b)).status_code == 403
        assert (
            self.c.post(
                url, headers=headers({"token": token("ops", "admin")})
            ).status_code
            == 200
        )
        assert self.offer(self.r)["order_id"] == oid

    def test_backoff(self):
        from store import retry

        oid = self.ready("backoff")
        now = time.time()
        with transaction():
            for i in range(4):
                retry(db, oid, now, "Failure")
                assert (
                    db.execute(
                        "select due from jobs where order_id=?", (oid,)
                    ).fetchone()[0]
                    == now + 2**i
                )

    def test_last_event_id(self):
        from stream import record, frames

        a = {"status": "READY", "location": None}
        cursor = record("trace", a)[-1][0]
        record("trace", dict(a, status="PICKED_UP"))

        async def run():
            stream = frames(
                "trace", time.time() + 1, lambda: dict(a, status="DELIVERED"), cursor
            )
            return [x async for x in stream]

        data = asyncio.run(run())
        assert len(data) == 2 and "PICKED_UP" in data[0] and "DELIVERED" in data[1]

    def test_bounded_replay(self):
        from stream import record

        for i in range(80):
            log = record("bounded", {"n": i})
        assert len(log) == 64 and log[0][1]["n"] == 16

    def test_vault_integrity(self):
        from vault import dump, restore

        with self.assertRaises(ValueError):
            restore(db, b"other", dump(db, b"test"))

    def test_vault_restore(self):
        import sqlite3
        from vault import dump, restore

        oid = self.ready("persist")
        copy = sqlite3.connect(":memory:", isolation_level=None)
        db.backup(copy)
        from vault import tables

        for t in tables:
            copy.execute("delete from " + t)
        copy.execute("delete from geo")
        restore(copy, b"key", dump(db, b"key"))
        assert (
            copy.execute("select status from orders where id=?", (oid,)).fetchone()[0]
            == "READY"
        )
        assert copy.execute("select count(*) from geo").fetchone()[0] > 0
        copy.close()

    def test_percentiles(self):
        from main import percentiles

        assert percentiles(range(1, 101)) == {"p50": 50, "p95": 95, "p99": 99}

    def test_sandbox_support_privacy(self):
        oid = self.create().json()["id"]
        res = self.c.post(
            "/api/showcase/ask", json={"order_id": oid, "question": "where?"}
        )
        assert res.status_code == 404

    def test_sandbox_dispatch_isolation(self):
        oid = self.ready("isolated")
        with transaction():
            db.execute("insert into sandbox values(?)", (self.shop["id"],))
            db.execute("delete from offers where order_id=?", (oid,))
            db.execute("update jobs set due=0 where order_id=?", (oid,))
        time.sleep(0.25)
        assert not db.execute(
            "select * from offers where order_id=?", (oid,)
        ).fetchone()

    def test_actor_hook_off(self):
        from unittest.mock import patch

        with patch.dict(os.environ, {"ENABLE_EVAL": "false"}):
            assert (
                self.c.post(
                    "/api/eval/actors",
                    json=dict(riders=1, customers=1, restaurants=1, near=point),
                ).status_code
                == 404
            )

    def test_capacity_database_guard(self):
        import sqlite3

        oid = self.ready("guard")
        assert self.accept(self.r, self.offer(self.r)) == 200
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute("update orders set rider_id=? where id=?", (self.s["id"], oid))

    def test_keyless_practice_scope(self):
        group = self.c.post(
            "/api/lab/start",
            json=dict(
                near=point, riders=1, customers=1, restaurants=1, rider_capacity=2
            ),
        ).json()
        customer = group["customers"][0]
        auth = headers(customer)
        own = self.c.post(
            "/api/orders",
            json=dict(restaurant_id=group["restaurants"][0]["id"], total=10),
            headers={**auth, "Idempotency-Key": "test"},
        ).json()["id"]

        def send(oid, path="/api/lab/payments"):
            t = str(int(time.time()))
            raw = json.dumps(
                dict(
                    id="lab-event",
                    type="payment.succeeded",
                    data=dict(order_id=oid, amount=10),
                )
            ).encode()
            sig = hmac.digest(
                group["practice_key"].encode(), t.encode() + b"." + raw, "sha256"
            ).hex()
            return self.c.post(
                path, content=raw, headers={**auth, "X-Signature": f"t={t},v1={sig}"}
            ).status_code

        assert send(self.create().json()["id"]) == 403
        assert send(own, "/api/payments/webhook") == 401
        assert send(own) == 200
        assert send(own) == 409
        db.execute(
            "update lab_customers set expires=0 where customer=?", (customer["id"],)
        )
        assert send(own) == 403

    def test_storage_failure_is_not_success(self):
        from unittest.mock import AsyncMock, patch

        with patch.object(app.state.vault, "confirmed", AsyncMock(return_value=False)):
            assert self.create().status_code == 503
        assert self.create().status_code == 201
        assert db.execute("select count(*) from orders").fetchone()[0] == 1

    def test_ledger_atomic_request(self):
        from vault import Vault
        from unittest.mock import Mock

        v = Vault()
        v.key = "test"
        v.rpc = Mock(return_value={"revision": 1})
        oid = self.create().json()["id"]
        assert self.pay(oid) == 200
        v.flush(db)
        batch = v.rpc.call_args.kwargs
        assert batch["changes"][0][0] == oid
        assert batch["changes"][0][5] == 1 and batch["receipts"] == [[oid, oid]]
        v.flush(db)
        assert v.rpc.call_count == 1
        from vault import replay, dump, unpack

        for _ in range(10):
            self.create()
        v.flush(db)
        db.execute("update actors set seen=123")
        v.flush(db)
        assert v.rpc.call_args.kwargs["body"].startswith("+")
        assert replay(b"test", v.previous) == unpack(b"test", dump(db, b"test"))

    def test_real_roads(self):
        from showcase import roads, interpolate

        for i in range(6):
            for a, b in [(i, i + 6), (i + 12, i)] + [(j + 6, i) for j in range(6)]:
                route = roads[f"{a}-{b}"]
                assert route["meters"] > 0
                assert interpolate(route, 0) == route["points"][0]
                assert interpolate(route, 1) == route["points"][-1]

    def test_support_history_and_receipt(self):
        oid = self.ready("ask")

        def ask(question):
            return self.c.post(
                "/api/support/ask",
                headers=headers(self.b),
                json={"order_id": oid, "question": question},
            ).json()

        assert "Payment confirmed" in ask("Did I pay?")["answer"]
        assert "PAID" in ask("show me the timeline")["answer"]

    def test_public_lab_disabled(self):
        from unittest.mock import patch

        with patch.dict(os.environ, {"ENABLE_EVAL": "false"}):
            assert (
                self.c.post(
                    "/api/lab/start",
                    json=dict(
                        near=point,
                        riders=1,
                        customers=1,
                        restaurants=1,
                        rider_capacity=2,
                    ),
                ).status_code
                == 404
            )

    def test_batch_confirmation(self):
        from vault import Vault
        from unittest.mock import Mock
        import threading

        async def run():
            v = Vault()
            v.config = "configured"
            v.key = "test"
            v.client = Mock()
            v.rpc = Mock(return_value={"revision": 1})
            v.thread = threading.Thread(target=v.loop, daemon=True)
            v.thread.start()
            try:
                assert all(await asyncio.gather(*[v.confirmed() for _ in range(8)]))
                assert v.rpc.call_count == 1
            finally:
                v.close()

        asyncio.run(run())

    def test_grouped_calls_enforce_roles_and_limits(self):
        path = "/api/lab/batch"
        call = dict(path="riders/" + self.r["id"] + "/offers", headers=headers(self.r))
        result = self.c.post(
            path,
            json=[call, {**call, "headers": headers(self.s)}, {**call, "headers": {}}],
        )
        assert [r["status"] for r in result.json()] == [200, 403, 401], result.text
        assert self.c.post(path, json=[call] * 49).status_code == 422
        assert (
            self.c.post(path, json=[{**call, "path": "lab/batch"}]).status_code == 422
        )
        assert (
            self.c.post(path, json=[{**call, "path": "orders/../admin"}]).status_code
            == 422
        )

    def test_grouped_creation_and_webhook(self):
        path = "/api/lab/batch"
        req = dict(
            path="orders",
            headers={
                **headers(self.b),
                "Content-Type": "application/json",
                "Idempotency-Key": "test",
            },
            raw=json.dumps(dict(restaurant_id=self.shop["id"], total=10)),
        )
        results = self.c.post(path, json=[req, req]).json()
        oid = results[0]["body"]["id"]
        assert results[1]["body"]["id"] == oid
        ts = str(int(time.time()))
        raw = json.dumps(
            dict(
                id="test", type="payment.succeeded", data=dict(order_id=oid, amount=10)
            )
        )
        sig = hmac.digest(b"test", (ts + "." + raw).encode(), "sha256").hex()
        payment = dict(
            path="payments/webhook",
            headers={"X-Signature": f"t={ts},v1={sig}"},
            raw=raw,
        )
        result = self.c.post(path, json=[payment, payment]).json()
        assert sorted(r["status"] for r in result) == [200, 409], result

    def test_incremental_writes_during_confirmation(self):
        from vault import Vault, replay
        from unittest.mock import Mock

        v = Vault()
        v.key = "key"
        v.rpc = Mock(return_value={"revision": 1})
        v.flush(db)
        oid = self.create().json()["id"]

        def during(**kwargs):
            assert self.pay(oid) == 200
            return {"revision": 2}

        v.rpc.side_effect = during
        v.flush(db)
        assert not replay(b"key", v.previous)["payments"]
        assert replay(b"key", v.previous)["audit"][0][1] == oid
        v.rpc.side_effect = None
        v.flush(db)
        assert replay(b"key", v.previous)["payments"] == [[oid, oid]]
        db.execute("delete from latency")
        db.execute("delete from audit where oid=?", (oid,))
        v.flush(db)
        assert replay(b"key", v.previous)["audit"] == []

    def test_offer_ttl_and_rider_boundary(self):
        from store import dispatch

        oid = self.ready("boundary")
        now = time.time()
        with transaction():
            db.execute("delete from attempts where order_id=?", (oid,))
            db.execute("update actors set seen=? where id=?", (now - 60, self.r["id"]))
            db.execute(
                "update actors set seen=? where id=?", (now - 59.9, self.s["id"])
            )
            dispatch(db, oid, now)
            row = db.execute("select * from offers where order_id=?", (oid,)).fetchone()
            assert row["rider_id"] == self.s["id"]
            assert row["expires"] == now + 30

    def test_head_health_and_degradation(self):
        assert self.c.head("/").status_code == 200
        assert self.c.head("/health").status_code == 200
        app.state.vault.status = "degraded"
        assert self.c.head("/health").status_code == 503
        assert self.c.get("/health").json()["error"]["code"] == 503

    def test_stale_instance_no_mutation(self):
        app.state.vault.stale.set()
        assert self.create().status_code == 503
        assert db.execute("select count(*) from orders").fetchone()[0] == 0

    def test_revision_conflict_vs_transient_outage(self):
        from vault import Vault
        from unittest.mock import Mock

        for revision in (0, 1):
            v = Vault()
            v.key = "test"
            v.rpc = Mock(
                side_effect=[
                    TimeoutError(),
                    {"revision": revision, "payload": "different"},
                ]
            )
            with self.assertRaises(TimeoutError):
                v.flush(db)
            assert v.stale.is_set() == bool(revision)
            assert v.previous is None

    def test_legacy_checkpoint_before_pools(self):
        from vault import dump, pack, unpack, replay

        old = unpack(b"test", dump(db, b"test"))
        del old["pools"]
        data = replay(b"test", pack(b"test", old))
        assert data["pools"] == [] and data["actors"] == old["actors"]

    def test_lab_pool_isolation(self):
        g = self.c.post(
            "/api/lab/start",
            json=dict(
                near=point, riders=1, restaurants=1, customers=1, rider_capacity=2
            ),
        ).json()
        rider = g["riders"][0]
        self.ping(rider, 12)
        self.ping(self.r, 12.005)
        oid = self.ready("regular")
        assert self.offer(self.r)["order_id"] == oid
        assert (
            self.c.post(
                "/api/orders",
                headers={**headers(g["customers"][0]), "Idempotency-Key": "x"},
                json=dict(restaurant_id=self.shop["id"], total=100),
            ).status_code
            == 403
        )

    def test_server_run_audit(self):
        for i in range(2):
            oid = self.ready(str(i))
            assert self.accept(self.r, self.offer(self.r)) == 200
            assert self.status(oid, "PICKED_UP", self.r) == 200
            assert self.status(oid, "DELIVERED", self.r) == 200

        def report(actor):
            return self.c.get("/api/lab/report", headers=headers(actor))

        r = report(self.b).json()
        assert r["paid"] == r["delivered"] == r["orders"] == 2
        assert (
            r["peak_load"] == 1
            and r["capacity_violations"] == r["assignment_conflicts"] == 0
        )
        assert r["first_offer_seconds"]["p95"] <= r["assignment_seconds"]["p95"]
        assert report(self.other).json()["orders"] == 0
        assert report(self.r).status_code == 403

    def test_decimal_receipt(self):
        b = dict(restaurant_id=self.shop["id"], items=[dict(price=2.675)])
        r = self.c.post(
            "/api/orders",
            headers={**headers(self.b), "Idempotency-Key": "money"},
            json=b,
        ).json()
        assert r["total"] == 2.68
        assert self.pay(r["id"], amount=2.68) == 200

    def test_delay_facts_from_audit(self):
        oid = self.ready("audit")
        self.offer(self.r)
        q = self.c.post(
            "/api/support/ask",
            headers=headers(self.b),
            json={"order_id": oid, "question": "What's taking so long?"},
        ).json()
        assert q["intent"] == "delay" and "get_history" in q["tool_calls"]
        assert q["evidence"]["offers_since_queue"] == 1
        assert "preparation" in q["evidence"]["completed_intervals_seconds"]

    def test_repoll_does_not_write_checkpoint(self):
        from vault import Vault
        from unittest.mock import Mock

        db.execute("update actors set seen=0")
        oid = self.ready("idle")
        v = Vault()
        v.key = "test"
        v.rpc = Mock(return_value={"revision": 1})
        v.flush(db)
        db.execute("update jobs set due=? where order_id=?", (time.time() + 100, oid))
        v.flush(db)
        assert v.rpc.call_count == 1

    def test_two_pending_offers_apply_detour_limit(self):
        db.execute("update actors set capacity=2 where id=?", (self.r["id"],))
        oid = self.ready("first")
        assert self.offer(self.r)["order_id"] == oid
        db.execute("update orders set lat=13 where id=?", (oid,))
        second = self.c.post(
            "/api/orders",
            headers={**headers(self.b), "Idempotency-Key": "far"},
            json=dict(
                total=10,
                restaurant_id=self.shop["id"],
                delivery_location=dict(lat=11, lng=77),
            ),
        ).json()["id"]
        assert (
            self.pay(second)
            == self.status(second, "ACCEPTED")
            == self.status(second, "READY")
            == 200
        )
        assert self.offer(self.s)["order_id"] == second

    def test_idle_probe_and_write_fencing(self):
        from vault import Vault
        from unittest.mock import Mock

        v = Vault()
        v.key = "test"
        v.config = "enabled"
        v.rpc = Mock(return_value={"revision": 1})
        v.flush(db)
        v.last_remote = time.monotonic() - 61
        v.flush(db)
        v.rpc.assert_called_with(probe=True)
        v.last_remote = time.monotonic() - 61
        v.rpc.return_value = {"revision": 2}
        with self.assertRaises(RuntimeError):
            v.flush(db)
        assert v.stale.is_set()

    def test_server_drains_fenced_writer(self):
        from serve import serve

        class Server:
            should_exit = False
            started = True

            async def serve(self):
                while not self.should_exit:
                    await asyncio.sleep(0.01)

        app.state.vault.stale.set()
        with self.assertLogs(level="ERROR"):
            assert asyncio.run(asyncio.wait_for(serve(app, Server()), timeout=2))
