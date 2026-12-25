import asyncio, httpx, os, time, sys, json, hmac, math, uuid


async def simulate(n, transport=None):
    start = time.monotonic()
    assigned = {}
    done = set()
    peak = 0
    base = os.getenv("BASE_URL", "http://127.0.0.1:8000")
    async with httpx.AsyncClient(
        base_url=base,
        transport=transport,
        timeout=60,
        trust_env=False,
        limits=httpx.Limits(max_connections=32, max_keepalive_connections=32),
    ) as client:

        async def api(path, a=None, b=None, **kw):
            headers = kw.pop("headers", {})
            if a:
                headers["Authorization"] = "Bearer " + a["token"]
            res = await client.request(
                "POST" if b is not None or kw else "GET",
                "/api/" + path,
                headers=headers,
                json=b,
                **kw,
            )
            res.raise_for_status()
            return res.json()

        actors = await api(
            "eval/actors",
            b=dict(
                riders=100,
                restaurants=1,
                customers=1,
                near=dict(lat=19, lng=73),
                rider_capacity=2,
            ),
        )
        riders = actors["riders"]
        shop = actors["restaurants"][0]
        buyer = actors["customers"][0]

        async def status(oid, a, s):
            return await api("orders/" + oid + "/status", a, dict(status=s))

        async def create(i):
            o = await api(
                "orders",
                buyer,
                dict(
                    restaurant_id=shop["id"],
                    total=100,
                    delivery_location=dict(lat=19.02, lng=73),
                ),
                headers={"Idempotency-Key": str(i)},
            )
            oid = o["id"]
            raw = json.dumps(
                dict(
                    id=uuid.uuid4().hex,
                    type="payment.succeeded",
                    data=dict(order_id=oid, amount=100),
                )
            ).encode()
            t = str(int(time.time()))
            sig = hmac.digest(
                os.environ["WEBHOOK_SECRET"].encode(), t.encode() + b"." + raw, "sha256"
            ).hex()
            await api(
                "payments/webhook",
                content=raw,
                headers={"X-Signature": f"t={t},v1={sig}"},
            )
            await status(oid, shop, "ACCEPTED")
            await status(oid, shop, "READY")
            return oid

        async def ride(i, r):
            nonlocal peak
            path = "riders/" + r["id"] + "/"
            active = {}
            ping = 0
            while len(done) < n:
                now = time.monotonic()
                if now >= ping:
                    await api(
                        path + "location",
                        r,
                        dict(lat=19 + i * 0.0001, lng=73 + 0.002 * math.sin(now + i)),
                    )
                    ping = now + 5
                for oid, when in list(active.items()):
                    if now - when > 5:
                        result = await status(oid, r, "DELIVERED")
                        assert result["rider_id"] == r["id"]
                        done.add(oid)
                        del active[oid]
                for f in (await api(path + "offers", r))["offers"]:
                    o = await api(path + "offers/" + f["offer_id"] + "/accept", r, {})
                    oid = o["id"]
                    assert oid not in assigned and o["rider_id"] == r["id"]
                    assigned[oid] = r["id"]
                    active[oid] = time.monotonic()
                    peak = max(peak, len(active))
                    assert len(active) <= r["capacity"]
                    await status(oid, r, "PICKED_UP")
                await asyncio.sleep(0.6)

        workers = [asyncio.create_task(ride(i, r)) for i, r in enumerate(riders)]
        ids = await asyncio.gather(*(create(i) for i in range(n)))
        await asyncio.gather(*workers)
        assert set(ids) == done == set(assigned)
        print(
            f"{n} delivered, 100 riders, peak load {peak}, zero duplicate assignments, elapsed {time.monotonic()-start:.2f}s"
        )


if __name__ == "__main__":
    asyncio.run(
        asyncio.wait_for(simulate(int(sys.argv[1]) if len(sys.argv) > 1 else 200), 120)
    )
