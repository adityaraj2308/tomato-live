"""Bounded two-order routing. Each stop must follow its own pickup."""

import math
from itertools import permutations


def distance(a, b):
    x, y = map(math.radians, (a["lat"], b["lat"]))
    h = (
        math.sin((x - y) / 2) ** 2
        + math.cos(x)
        * math.cos(y)
        * math.sin(math.radians(a["lng"] - b["lng"]) / 2) ** 2
    )
    return 12742 * math.asin(min(1, math.sqrt(h)))


def plan(d, rider, orders):
    stops = {}
    for o in orders:
        if o["status"] == "READY":
            stops[o["id"], "pickup"] = d.execute(
                "select lat,lng from actors where id=?", (o["restaurant_id"],)
            ).fetchone()
        stops[o["id"], "dropoff"] = o

    def options():
        for seq in permutations(stops):
            current = rider
            km = seconds = 0
            path = []
            for oid, kind in seq:
                if kind == "dropoff" and (oid, "pickup") in seq[len(path) :]:
                    break
                dest = stops[oid, kind]
                leg = distance(current, dest)
                km += leg
                seconds += 216 * leg + (
                    120
                    if kind == "pickup"
                    and (not path or path[-1]["kind"] != "pickup" or leg > 0.025)
                    else 0
                )
                path.append(
                    dict(
                        order_id=oid,
                        kind=kind,
                        lat=dest["lat"],
                        lng=dest["lng"],
                        eta_seconds=round(seconds),
                    )
                )
                current = dest
            else:
                yield seconds, km, path

    _, km, path = min(options(), key=lambda v: v[:2])
    return {"km": round(km, 4), "stops": path}


def active(d, rid):
    return d.execute(
        "select * from orders where rider_id=? and status in ('READY','PICKED_UP') order by changed,id",
        (rid,),
    ).fetchall()


def route(d, rider):
    orders = active(d, rider["id"])
    if not orders:
        return {"stops": [], "km": 0, "batched": False}
    if len(orders) == 2:
        pair = plan(d, rider, orders)
        singles = [plan(d, rider, [o]) for o in orders]

        # Compare against driving both deliveries consecutively, including repositioning.
        def serial(first, second):
            return singles[first]["km"] + plan(d, orders[first], [orders[second]])["km"]

        baseline = min(serial(0, 1), serial(1, 0))
        kinds = [s["kind"] for s in pair["stops"]]
        pair.update(
            batched=kinds[:2] == ["pickup", "pickup"]
            or "PICKED_UP" in [o["status"] for o in orders],
            saved_km=round(max(0, baseline - pair["km"]), 4),
        )
        return pair
    # Bound factorial work even when a fleet configures capacity above two.
    stops = []
    km = elapsed = 0
    pos = rider
    for o in orders:
        leg = plan(d, pos, [o])
        for stop in leg["stops"]:
            stop["eta_seconds"] += elapsed
            stops.append(stop)
        km += leg["km"]
        elapsed = stops[-1]["eta_seconds"]
        pos = o
    return dict(km=round(km, 4), stops=stops, batched=False)
