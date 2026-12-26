"""Small shared synthetic fleet. Tokens and signing key never leave the server."""

import asyncio, json, time, hmac, logging, math
import httpx
from pathlib import Path
from bisect import bisect_left
from store import db, transaction, one, uid

# Project fixed Bengaluru coordinates into a compact 900 by 500 coordinate space.
shops = [
    ("Olive & Co", 205, 184),
    ("Spice Route", 480, 147),
    ("Bento House", 702, 284),
    ("Dosa District", 385, 353),
    ("The Daily Grind", 655, 115),
    ("Saffron Kitchen", 125, 320),
]
drops = [(403, 83), (726, 174), (543, 410), (185, 418), (427, 244), (306, 255)]
names = ["Anika R.", "Rohan K.", "Dev S.", "Isha M.", "Kabir A.", "Neha P."]


def point(x, y):
    return {"lat": 12.99 - y * 0.0001, "lng": 77.55 + x * 0.0001}


def xy(row):
    return [round((row["lng"] - 77.55) * 10000), round((12.99 - row["lat"]) * 10000)]


roads = json.loads(Path(__file__).with_name("roads.json").read_text())
for leg in roads.values():
    points = leg["points"]
    lengths = [0]
    for a, b in zip(points, points[1:]):
        lengths.append(lengths[-1] + math.dist(a, b))
    leg["lengths"] = lengths


def interpolate(leg, fraction):
    ls = leg["lengths"]
    d = ls[-1] * min(1, max(0, fraction))
    i = min(len(ls) - 1, max(1, bisect_left(ls, d)))
    a, b = leg["points"][i - 1 : i + 1]
    t = (d - ls[i - 1]) / max(0.0001, ls[i] - ls[i - 1])
    return [a[j] + (b[j] - a[j]) * t for j in (0, 1)]


class Fleet:
    def __init__(self):
        self.last = 0
        self.trips = {}
        self.origin = list(range(12, 18))
        self.task = None
        self.orders = []
        self.people = []
        self.riders = []
        self.customer = None
        self.problem = False

    def visit(self, app, secret):
        self.last = time.monotonic()
        if not self.task or self.task.done():
            self.task = asyncio.create_task(self.run(app, secret))

    async def run(self, app, secret):
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("showcase", 0)),
                base_url="http://local/api/",
            ) as client:

                async def call(path, user=None, data=None, **headers):
                    if user:
                        headers["Authorization"] = "Bearer " + user["token"]
                    r = await client.request(
                        "POST" if data is not None else "GET",
                        path,
                        content=json.dumps(data) if data is not None else None,
                        headers={"Content-Type": "application/json", **headers},
                    )
                    r.raise_for_status()
                    return r.json()

                if self.customer:
                    from main import token

                    for role, group in (
                        ("customer", [self.customer]),
                        ("rider", self.riders),
                        ("restaurant", self.people),
                    ):
                        for a in group:
                            a["token"] = token(a["id"], role)
                if not self.customer:
                    actors = await call(
                        "eval/actors",
                        data=dict(
                            riders=6,
                            restaurants=6,
                            customers=1,
                            near=point(400, 250),
                            rider_capacity=1,
                        ),
                    )
                    self.customer = actors["customers"][0]
                    self.riders = actors["riders"]
                    self.people = actors["restaurants"]
                    with transaction():
                        for user in self.people + self.riders + [self.customer]:
                            db.execute("insert into sandbox values(?)", (user["id"],))
                        for user, (_, x, y) in zip(self.people, shops):
                            p = point(x, y)
                            db.execute(
                                "update actors set lat=?,lng=? where id=?",
                                (p["lat"], p["lng"], user["id"]),
                            )
                    for i, r in enumerate(self.riders):
                        _, x, y = shops[i]
                        await call(
                            "riders/" + r["id"] + "/location", r, point(x - 64, y + 47)
                        )

                async def create(i):
                    shop = self.people[i]
                    oid = (
                        await call(
                            "orders",
                            self.customer,
                            dict(
                                restaurant_id=shop["id"],
                                delivery_location=point(*drops[i]),
                                total=180 + i * 45,
                            ),
                            **{"Idempotency-Key": uid()},
                        )
                    )["id"]
                    event = dict(
                        id=uid(),
                        type="payment.succeeded",
                        data=dict(order_id=oid, amount=180 + i * 45),
                    )
                    t = str(int(time.time()))
                    sig = hmac.digest(
                        secret, (t + "." + json.dumps(event)).encode(), "sha256"
                    ).hex()
                    await call(
                        "payments/webhook",
                        data=event,
                        **{"X-Signature": "t=" + t + ",v1=" + sig},
                    )
                    await call(
                        "orders/" + oid + "/status", shop, dict(status="ACCEPTED")
                    )
                    self.orders.insert(0, (oid, i))
                    self.orders = self.orders[:80]

                while time.monotonic() - self.last < 120:
                    self.problem = False
                    rows = [
                        (one("select * from orders where id=?", oid), i)
                        for oid, i in self.orders
                    ]
                    for i in range(6):
                        o = next((o for o, j in rows if j == i), None)
                        if not o or (
                            o["status"] == "DELIVERED"
                            and time.time() - o["changed"] > 14
                        ):
                            await create(i)
                        elif (
                            o["status"] == "ACCEPTED"
                            and time.time() - o["changed"] > i * 3
                        ):
                            await call(
                                "orders/" + o["id"] + "/status",
                                self.people[i],
                                dict(status="READY"),
                            )
                    for index, r in enumerate(self.riders):
                        path = "riders/" + r["id"] + "/"
                        x, y = xy(one("select * from actors where id=?", r["id"]))
                        job = next(
                            (
                                (o, i)
                                for o, i in rows
                                if o["rider_id"] == r["id"]
                                and o["status"] in ("READY", "PICKED_UP")
                            ),
                            None,
                        )
                        if job:
                            o, i = job
                            pickup = o["status"] == "READY"
                            dest = i if pickup else i + 6
                            start = self.origin[index] if pickup else i
                            code = f"{start}-{dest}"
                            key = (o["id"], pickup)
                            if code not in roads:
                                code = f"{i+12}-{i}"
                            leg = roads[code]
                            # Playback at an accelerated pace, with the road travel time shown as ETA.
                            duration = max(10, min(55, leg["seconds"] / 9))
                            fraction = min(1, (time.time() - o["changed"]) / duration)
                            x, y = interpolate(leg, fraction)
                            self.trips[o["id"]] = (
                                code,
                                fraction,
                                round(
                                    (1 - fraction) * leg["seconds"]
                                    + (
                                        roads[f"{i}-{i+6}"]["seconds"] + 120
                                        if pickup
                                        else 0
                                    )
                                ),
                            )
                        await call(path + "location", r, point(x, y))
                        if job and fraction >= 1:
                            await call(
                                "orders/" + o["id"] + "/status",
                                r,
                                dict(status="PICKED_UP" if pickup else "DELIVERED"),
                            )
                            if not pickup:
                                self.origin[index] = dest
                                self.trips.pop(o["id"], None)
                        for offer in (await call(path + "offers", r))["offers"]:
                            await call(
                                path + "offers/" + offer["offer_id"] + "/accept", r, {}
                            )
                    await asyncio.sleep(2)
        except Exception:
            self.problem = True
            logging.exception("Showcase stopped")

    def snapshot(self, read, stats):
        riders = []
        for i, r in enumerate(self.riders):
            row = one("select * from actors where id=?", r["id"])
            riders.append(
                dict(name=names[i], pos=xy(row), online=time.time() - row["seen"] < 60)
            )
        orders = []
        latencies = []
        for oid, i in self.orders:
            o = one("select * from orders where id=?", oid)
            data = read(o)
            latency = one("select seconds from latency where oid=?", oid)
            if latency:
                latencies.append(latency[0])
            trip = (
                self.trips.get(oid)
                if o["status"] in ("READY", "PICKED_UP") and o["rider_id"]
                else None
            )
            orders.append(
                dict(
                    id=oid,
                    shop=shops[i][0],
                    start=shops[i][1:],
                    end=drops[i],
                    status=o["status"],
                    eta=trip[2] if trip else data["eta_seconds"],
                    road=trip[0] if trip else None,
                    delivery=f"{i}-{i+6}",
                    progress=trip[1] if trip else 0,
                    total=o["total"],
                    created=o["created"],
                    rider=next(
                        (
                            j
                            for j, r in enumerate(self.riders)
                            if r["id"] == o["rider_id"]
                        ),
                        None,
                    ),
                    seconds=round(latency[0], 3) if latency else None,
                )
            )
        return dict(
            orders=orders, riders=riders, latency=stats(latencies), problem=self.problem
        )


fleet = Fleet()
