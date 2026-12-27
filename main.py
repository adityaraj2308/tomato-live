from vault import Vault
from showcase import fleet
from routing import active, route
from stream import frames, notify, record
from guard import Guard
from store import pressure, pool
from support import classify_delay
from fastapi.responses import FileResponse
import asyncio, os, json, time, threading, hmac, hashlib, jwt
from contextlib import asynccontextmanager
from typing import Literal, Annotated
from fastapi import FastAPI, Depends, Header, Request, HTTPException
from fastapi.security import HTTPBearer
from fastapi.responses import JSONResponse, StreamingResponse, RedirectResponse
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as HTTPError
from pydantic import BaseModel, Field, AliasChoices, ValidationError
from store import db, one, transaction, worker, uid, locate, load, clear, distance
from support import answer

secret = os.environ["JWT_SECRET"]
webhook = os.environ["WEBHOOK_SECRET"].encode()
if len(secret) < 32 or not webhook:
    raise RuntimeError("Configure secrets")


@asynccontextmanager
async def lifespan(app):
    app.state.vault = Vault()
    await asyncio.to_thread(app.state.vault.start)
    stop = threading.Event()
    loop = asyncio.get_running_loop()
    thread = threading.Thread(
        target=worker,
        args=(stop, lambda oid, rid: loop.call_soon_threadsafe(publish, oid, rid)),
        daemon=True,
    )
    app.state.worker = thread
    thread.start()
    yield
    if fleet.task and not fleet.task.done():
        fleet.task.cancel()
        await asyncio.gather(fleet.task, return_exceptions=True)
    stop.set()
    thread.join()
    await asyncio.to_thread(app.state.vault.close)


app = FastAPI(
    title="Tomato Live",
    version="4.1",
    description="Live order dispatch  |  [Run the interactive delivery demo](/demo)  |  [Walkthrough](https://github.com/adityaraj2308/tomato-live#readme)",
    lifespan=lifespan,
)


app.add_middleware(Guard)


def check(ok, msg="Forbidden", code=403):
    if not ok:
        raise HTTPException(code, msg)


@app.exception_handler(HTTPError)
@app.exception_handler(RequestValidationError)
@app.exception_handler(Exception)
async def error(req, e):
    code = getattr(
        e, "status_code", 422 if isinstance(e, RequestValidationError) else 500
    )
    msg = getattr(e, "detail", "Invalid input" if code == 422 else "Internal error")
    return JSONResponse({"error": {"code": code, "message": msg}}, status_code=code)


def token(id, role):
    return jwt.encode(
        dict(sub=id, role=role, exp=int(time.time()) + 86400), secret, algorithm="HS256"
    )


windows = {}


def limit(key, maximum):
    minute = int(time.time() / 60)
    if minute not in windows:
        windows.clear()
        windows[minute] = {}
    entries = windows[minute]
    entries[key] = entries.get(key, 0) + 1
    check(entries[key] <= maximum, "Too many requests", 429)


async def auth(credentials=Depends(HTTPBearer(auto_error=False))):
    try:
        user = jwt.decode(
            credentials.credentials if credentials else "",
            secret,
            algorithms=["HS256"],
            options={"require": ["exp", "role", "sub"]},
        )
        limit(user["sub"], 3000)
        return user
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Invalid bearer token")


User = Annotated[dict, Depends(auth)]


class Point(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


Count = Annotated[int, Field(ge=0, le=500)]


class Seed(BaseModel):
    riders: Count
    restaurants: Count
    customers: Count
    near: Point
    rider_capacity: int = Field(default=2, ge=1, le=10)


@app.head("/", include_in_schema=False)
@app.get("/", include_in_schema=False)
async def root():
    return FileResponse("index.html")


@app.get("/demo", include_in_schema=False)
async def demo():
    check(os.getenv("ENABLE_EVAL", "").lower() in ("1", "true"), "Disabled", 404)
    return FileResponse(
        "demo.html", headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"}
    )


def publish(oid, rid=None):
    if oid:
        o = one("select * from orders where id=?", oid)
        if o:
            record(oid, snapshot(o))
        notify(oid)
    if rid:
        for row in active(db, rid):
            if row["id"] != oid:
                record(row["id"], snapshot(row))
                notify(row["id"])


@app.get("/api/riders/{id}/route", tags=["Dispatch"])
async def itinerary(id: str, u: User):
    """Ordered pickup and delivery stops for this rider, with cumulative ETAs."""
    check(u["role"] == "rider" and u["sub"] == id)
    r = actor(id)
    check(r and r["seen"] > time.time() - 60, "Refresh rider location", 409)
    return route(db, r)


@app.get("/api/admin/dispatch", tags=["Operations"])
async def ops(u: User):
    check(u["role"] == "admin")
    now = time.time()
    counts = {}
    for row in db.execute(
        "select * from orders where status in ('PLACED','ACCEPTED','READY','PICKED_UP')"
    ):
        reason, _ = classify_delay(row, snapshot(row))
        counts[reason] = counts.get(reason, 0) + 1
    return dict(
        **pressure(db, now),
        online=one("select count(*) from actors where seen>?", now - 60)[0],
        open_offers=one("select count(*) from offers where expires>?", now)[0],
        assignment_seconds=percentiles(
            [
                r[0]
                for r in db.execute(
                    "select seconds from latency order by rowid desc limit 5000"
                )
            ]
        ),
        dead_letters=[
            dict(r) for r in db.execute("select * from failures where dead=1 limit 100")
        ],
        stage_counts=counts,
    )


@app.head("/health", include_in_schema=False)
@app.get("/health")
async def health():
    check(app.state.worker.is_alive(), "Worker unavailable", 503)
    v = app.state.vault
    check(v.status != "degraded" and not v.stale.is_set(), "Storage unavailable", 503)
    if v.config:
        check(
            v.thread.is_alive() and (v.last_ok is None or time.time() - v.last_ok < 45),
            "Checkpoint worker unavailable",
            503,
        )
    return {
        "ok": bool(one("select 1")),
        "unix": int(time.time()),
        "storage": app.state.vault.status,
        "revision": app.state.vault.revision,
    }


@app.post("/api/eval/actors")
async def seed(s: Seed, request: Request):
    limit(("seed", request.client.host if request.client else "local"), 120)
    check(os.getenv("ENABLE_EVAL", "").lower() in ("1", "true"), "Disabled", 404)
    result = {}
    with transaction():
        for role in ("restaurant", "customer", "rider"):
            rows = result[role + "s"] = []
            for _ in range(getattr(s, role + "s")):
                id = uid()
                db.execute(
                    "insert into actors values(?,?,?,?,0,?)",
                    (id, role, s.near.lat, s.near.lng, s.rider_capacity),
                )
                row = dict(id=id, token=token(id, role))
                if role == "rider":
                    row.update(capacity=s.rider_capacity)
                rows.append(row)
    return result


@app.post("/api/riders/{id}/location")
async def ping(id: str, p: Point, u: User):
    check(u["role"] == "rider" and u["sub"] == id)
    check(actor(id), "Expired actor", 401)
    with transaction():
        locate(id, p.lat, p.lng, time.time())
    publish(None, id)
    return {"online": True}


def actor(id):
    return one("select * from actors where id=?", id)


def order(id, u):
    o = one("select * from orders where id=?", id)
    check(o, "Order not found", 404)
    check(u["role"] == "admin" or u["sub"] == o[u["role"] + "_id"])
    return o


def snapshot(o):
    data = {
        k: o[k]
        for k in ("id", "total", "status", "restaurant_id", "customer_id", "rider_id")
    }
    data.update(paid=bool(o["paid"]), location=None, eta_seconds=None)
    if o["status"] == "DELIVERED":
        data["eta_seconds"] = 0
    if o["rider_id"] and o["status"] in ("READY", "PICKED_UP"):
        r = actor(o["rider_id"])
        if time.time() - r["seen"] < 60:
            journey = route(db, r)
            if not any(stop["order_id"] == o["id"] for stop in journey["stops"]):
                return snapshot(one("select * from orders where id=?", o["id"]))
            stop = next(
                s
                for s in journey["stops"]
                if s["kind"] == "dropoff" and s["order_id"] == o["id"]
            )
            data.update(
                location={k: r[k] for k in ("lat", "lng", "seen")},
                eta_seconds=stop["eta_seconds"],
                batched=journey["batched"],
            )
    if o["id"] in fleet.trips and data["location"]:
        data["eta_seconds"] = fleet.trips[o["id"]][2]
    return data


Money = Annotated[float, Field(gt=0, le=1e9, allow_inf_nan=False)]


class Item(BaseModel):
    name: str = "item"
    quantity: int = Field(
        1, ge=1, le=1000, validation_alias=AliasChoices("quantity", "qty")
    )
    price: Money = Field(validation_alias=AliasChoices("price", "unit_price"))


class Create(BaseModel):
    restaurant_id: str
    total: Money | None = None
    items: list[Item] = Field(default_factory=list, max_length=100)
    delivery_location: Point | None = Field(
        None,
        validation_alias=AliasChoices(
            "delivery_location", "dropoff", "delivery_address"
        ),
    )


class RiderPosition(Point):
    seen: float


class OrderView(BaseModel):
    id: str
    total: float
    status: Literal[
        "PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"
    ]
    restaurant_id: str
    customer_id: str
    rider_id: str | None
    location: RiderPosition | None
    paid: bool
    eta_seconds: int | None = Field(
        description="Seconds to dropoff, or null without fresh location data."
    )
    batched: bool = False


class OfferView(BaseModel):
    offer_id: str
    order_id: str


class OffersView(BaseModel):
    offers: list[OfferView]


class SupportView(BaseModel):
    answer: str
    intent: str
    delay_reason: str
    order: OrderView
    tool_calls: list[str]
    evidence: dict


@app.post(
    "/api/orders",
    status_code=201,
    response_model=OrderView,
    response_model_exclude_unset=True,
)
async def create(
    b: Create,
    u: User,
    key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)],
):
    check(u["role"] == "customer")
    check(actor(u["sub"]), "Expired actor", 401)
    check(key.strip(), "Empty key", 422)
    shop = actor(b.restaurant_id)
    check(
        bool(one("select 1 from sandbox where actor=?", b.restaurant_id))
        == bool(one("select 1 from sandbox where actor=?", u["sub"]))
    )
    check(shop and shop["role"] == "restaurant", "Unknown restaurant", 404)
    check(pool(db, b.restaurant_id) == pool(db, u["sub"]))
    from decimal import Decimal, ROUND_HALF_UP

    total = (
        float(
            sum(i.quantity * Decimal(str(i.price)) for i in b.items).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        )
        if b.items
        else b.total
    )
    check(
        total and total <= 1e9 and (b.total is None or b.total == total),
        "Provide a positive matching total",
        422,
    )
    p = b.delivery_location or Point(**dict(actor(u["sub"])))
    fingerprint = hashlib.sha256(b.model_dump_json().encode()).hexdigest()
    with transaction():
        prev = one("select * from orders where customer_id=? and key=?", u["sub"], key)
        if prev:
            check(
                prev["fingerprint"] == fingerprint,
                "Key reused with different order",
                409,
            )
            return snapshot(prev)
        id = uid()
        now = time.time()
        db.execute(
            "insert into orders values(?,?,?,?,'PLACED',0,NULL,?,?,?,?,?,?)",
            (
                id,
                u["sub"],
                b.restaurant_id,
                total,
                p.lat,
                p.lng,
                now,
                now,
                key,
                fingerprint,
            ),
        )
    return snapshot(order(id, u))


@app.get(
    "/api/orders/{id}", response_model=OrderView, response_model_exclude_unset=True
)
async def get(id: str, u: User):
    return snapshot(order(id, u))


class Payment(BaseModel):
    order_id: str
    amount: Money


class Event(BaseModel):
    id: str = Field(min_length=1, max_length=200, pattern=r"\S")
    type: Literal["payment.succeeded"]
    data: Payment


@app.post(
    "/api/payments/webhook",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "example": {
                            "id": "evt1",
                            "type": "payment.succeeded",
                            "data": {"order_id": "...", "amount": 100},
                        }
                    }
                }
            },
        }
    },
)
async def pay(req: Request, x_signature: str = Header("")):
    return await verify_payment(req, x_signature, webhook)


async def verify_payment(req, x_signature, key, customer=None):
    raw = await req.body()
    import re

    m = re.fullmatch(r"t=([0-9]{1,12}),v1=([a-fA-F0-9]{64})", x_signature)
    check(
        m
        and abs(time.time() - int(m[1])) <= 300
        and hmac.compare_digest(
            m[2].lower(),
            hmac.digest(key, m[1].encode() + b"." + raw, "sha256").hex(),
        ),
        "Invalid signature",
        401,
    )
    try:
        e = Event.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(422, "Invalid event")
    with transaction():
        o = one("select * from orders where id=?", e.data.order_id)
        check(o, "Unknown order", 404)
        if customer:
            check(customer == o["customer_id"])
            e.id = "lab-" + customer + "-" + e.id
        check(
            o["status"] == "PLACED"
            and not o["paid"]
            and not one("select 1 from payments where id=?", e.id),
            "Duplicate or closed",
            409,
        )
        check(o["total"] == e.data.amount, "Amount mismatch", 422)
        db.execute("insert into payments values(?,?)", (e.id, o["id"]))
        db.execute(
            "update orders set paid=1,changed=? where id=?", (time.time(), o["id"])
        )
    publish(o["id"])
    return {"paid": True}


class Change(BaseModel):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


@app.post(
    "/api/orders/{id}/status",
    response_model=OrderView,
    response_model_exclude_unset=True,
)
async def change(id: str, b: Change, u: User):
    with transaction():
        o = order(id, u)
        old, new = o["status"], b.status
        if new == "CANCELLED":
            check(
                u["role"] in ("restaurant", "admin")
                or (u["role"] == "customer" and old == "PLACED")
            )
            check(old in ("PLACED", "ACCEPTED", "READY"), "Cannot cancel", 409)
            clear(id)
        else:
            check(
                dict(
                    PLACED="ACCEPTED",
                    ACCEPTED="READY",
                    READY="PICKED_UP",
                    PICKED_UP="DELIVERED",
                ).get(old)
                == new
                and o["paid"],
                "Illegal transition or unpaid",
                409,
            )
            delivery = new in ("PICKED_UP", "DELIVERED")
            check(u["role"] in ("admin", "rider" if delivery else "restaurant"))
            check(not delivery or o["rider_id"], "No rider", 409)
            if new == "READY":
                db.execute("insert into jobs values(?,?)", (id, time.time()))
        db.execute(
            "update orders set status=?,changed=? where id=?", (new, time.time(), id)
        )
    publish(id, o["rider_id"])
    return snapshot(order(id, u))


@app.get(
    "/api/riders/{id}/offers",
    response_model=OffersView,
    response_model_exclude_unset=True,
)
async def offers(id: str, u: User):
    check(u["role"] == "rider" and id == u["sub"])
    return {
        "offers": [
            dict(r)
            for r in db.execute(
                "select offer_id,order_id from offers where rider_id=? and expires>?",
                (id, time.time()),
            )
        ]
    }


@app.post(
    "/api/riders/{id}/offers/{offerId}/accept",
    response_model=OrderView,
    response_model_exclude_unset=True,
)
async def accept(id: str, offerId: str, u: User):
    check(u["role"] == "rider" and id == u["sub"])
    with transaction():
        now = time.time()
        f = one(
            "select * from offers where offer_id=? and rider_id=? and expires>?",
            offerId,
            id,
            now,
        )
        r = actor(id)
        check(
            f and r["seen"] > now - 60 and load(db, id) < r["capacity"],
            "Expired, offline or full",
            409,
        )
        oid = f["order_id"]
        check(
            db.execute(
                "update orders set rider_id=?,changed=? where id=? and rider_id is null and status='READY'",
                (id, now, oid),
            ).rowcount,
            "Already assigned",
            409,
        )
        clear(oid)
    publish(oid, id)
    return snapshot(order(oid, u))


@app.get(
    "/api/orders/{id}/track",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def track(id: str, u: User, last_event_id: str | None = Header(None)):
    order(id, u)

    return StreamingResponse(
        frames(id, u["exp"], lambda: snapshot(order(id, u)), last_event_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/streets.js", include_in_schema=False)
async def street_script():
    return FileResponse("streets.js", media_type="application/javascript")


class Ask(BaseModel):
    tool: Literal["timeline", "payment", "track", "delay"] | None = None
    order_id: str
    question: str = Field(
        pattern=r"\S",
        min_length=1,
        max_length=500,
        validation_alias=AliasChoices("question", "message"),
    )


@app.post(
    "/api/support/ask", response_model=SupportView, response_model_exclude_unset=True
)
async def ask(b: Ask, u: User):
    check(u["role"] in ("customer", "admin"))

    def dispatch_facts(oid):
        offer = one(
            "select expires from offers where order_id=? and expires>?",
            oid,
            time.time(),
        )
        return dict(
            offer_pending=bool(offer),
            attempts=one("select count(*) from attempts where order_id=?", oid)[0],
        )

    result = answer(
        b.question, lambda: order(b.order_id, u), snapshot, dispatch_facts, b.tool
    )
    if result["intent"] == "delay":
        events = (await history(b.order_id, u))["events"]
        from support import explain_wait

        explain_wait(result, events)
    if result["intent"] == "timeline":
        events = (await history(b.order_id, u))["events"]
        result["tool_calls"].append("get_history")
        result["evidence"]["timeline"] = events[-8:]
        result["answer"] = (
            "Order " + b.order_id + " · " + " → ".join(e["kind"] for e in events[-8:])
        )
    elif result["intent"] == "payment":
        paid = one("select 1 from payments where order_id=?", b.order_id)
        result["tool_calls"].append("check_payment")
        result["evidence"]["paid"] = bool(paid)
        result["answer"] = (
            "Order "
            + b.order_id
            + (
                ". Payment confirmed."
                if paid
                else ". Payment is awaiting confirmation."
            )
        )
    return result


def percentiles(values):
    import math

    v = sorted(values)
    return {
        f"p{p}": round(v[math.ceil(len(v) * p / 100) - 1], 3) if v else None
        for p in (50, 95, 99)
    }


@app.get("/api/orders/{id}/history")
async def history(id: str, u: User):
    order(id, u)
    return {
        "events": [
            dict(r)
            for r in db.execute(
                "select seq,kind,at from audit where oid=? order by seq", (id,)
            )
        ]
    }


@app.post("/api/admin/retry/{id}")
async def requeue(id: str, u: User):
    check(u["role"] == "admin")
    with transaction():
        check(
            db.execute("delete from failures where oid=? and dead=1", (id,)).rowcount,
            "No failed job",
            404,
        )
        db.execute("insert into jobs values(?,?)", (id, time.time()))
    return {"queued": True}


@app.get("/api/showcase", include_in_schema=False)
async def overview(request: Request):
    check(os.getenv("ENABLE_EVAL", "").lower() in ("1", "true"), "Disabled", 404)
    limit(("screen", request.client.host if request.client else "local"), 300)
    fleet.visit(app, webhook)
    return fleet.snapshot(snapshot, percentiles)


@app.post("/api/showcase/ask", include_in_schema=False)
async def public_help(b: Ask, request: Request):
    limit(("questions", request.client.host if request.client else "local"), 60)
    check(
        fleet.customer and any(oid == b.order_id for oid, _ in fleet.orders),
        "Unknown demo order",
        404,
    )
    return await ask(b, {"sub": fleet.customer["id"], "role": "customer"})


def practice_key(customer):
    return hmac.digest(
        secret.encode(), ("lab-payment:" + customer).encode(), "sha256"
    ).hex()


@app.post("/api/lab/start", include_in_schema=False)
async def lab_start(request: Request, s: Seed):
    check(
        s.riders in (1, 100)
        and s.restaurants == s.customers == 1
        and s.rider_capacity == 2,
        "Unknown simulation",
        422,
    )
    limit(("lab", request.client.host if request.client else "local"), 6)
    group = await seed(s, request)
    buyer = group["customers"][0]
    with transaction():
        db.executemany(
            "insert into pools values(?,?)",
            [
                (actor["id"], buyer["id"])
                for members in group.values()
                for actor in members
            ],
        )
        db.execute(
            "insert into lab_customers values(?,?)", (buyer["id"], time.time() + 300)
        )
    group["practice_key"] = practice_key(buyer["id"])
    return group


@app.post("/api/lab/payments", include_in_schema=False)
async def lab_pay(req: Request, u: User, x_signature: str = Header("")):
    check(
        os.getenv("ENABLE_EVAL", "").lower() in ("1", "true")
        and u["role"] == "customer"
    )
    check(
        one(
            "select 1 from lab_customers where customer=? and expires>?",
            u["sub"],
            time.time(),
        ),
        "Practice session expired",
        403,
    )
    return await verify_payment(
        req, x_signature, practice_key(u["sub"]).encode(), u["sub"]
    )


@app.get("/api/showcase/roads", include_in_schema=False)
async def roads():
    return FileResponse("roads.json")


class LabCall(BaseModel):
    path: str = Field(
        pattern=r"^(orders(/[0-9a-f]{32}(/status)?)?|lab/payments|payments/webhook|riders/[0-9a-f]{32}/(location|offers(/[0-9a-f]{32}/accept)?))$"
    )
    headers: dict[
        Literal["Authorization", "X-Signature", "Idempotency-Key", "Content-Type"],
        Annotated[str, Field(pattern=r"^[ -~]{1,1024}$")],
    ]
    raw: str | None = Field(default=None, max_length=4096)


@app.post("/api/lab/batch", tags=["Dispatch"])
async def lab_batch(
    request: Request,
    calls: Annotated[list[LabCall], Field(min_length=1, max_length=48)],
):
    """Multiplex independent HTTP requests. Each executes its normal middleware, validation, authorization and transaction."""
    import httpx

    check(os.getenv("ENABLE_EVAL", "").lower() in ("1", "true"), "Disabled", 404)
    host = request.client.host if request.client else "local"
    limit(("batches", host), 600)
    transport = httpx.ASGITransport(app=app, client=(host, 0))
    async with httpx.AsyncClient(
        transport=transport, base_url="http://internal"
    ) as client:

        async def invoke(call):
            result = await client.request(
                "GET" if call.raw is None else "POST",
                "/api/" + call.path,
                headers=call.headers,
                content=call.raw,
            )
            return {"status": result.status_code, "body": result.json()}

        return await asyncio.gather(*(invoke(c) for c in calls))


@app.get("/api/lab/report", tags=["Dispatch"])
async def run_report(u: User):
    """Audit one customer's last 300 orders. Does not return actor identifiers."""
    check(os.getenv("ENABLE_EVAL", "").lower() in ("1", "true"), "Disabled", 404)
    check(u["role"] == "customer")
    events = db.execute(
        """with sample as (
      select id from orders where customer_id=? order by created desc limit 300
    ) select a.oid,a.kind,a.at,a.rider,r.capacity from sample
      join audit a on a.oid=sample.id left join actors r on r.id=a.rider
      order by a.seq""",
        (u["sub"],),
    )
    stages = {}
    held = {}
    loads = {}
    peak = conflicts = overloads = 0
    for oid, kind, at, rider, capacity in events:
        stages.setdefault(oid, {}).setdefault(kind, at)
        if kind == "ASSIGNED":
            if oid in held:
                conflicts += 1
            held[oid] = rider
            loads[rider] = loads.get(rider, 0) + 1
            peak = max(peak, loads[rider])
            if loads[rider] > capacity:
                overloads += 1
        elif kind in {"REQUEUED", "DELIVERED", "CANCELLED"} and oid in held:
            loads[held.pop(oid)] -= 1

    def duration(kind):
        return percentiles(
            [
                max(0, s[kind] - s["READY"])
                for s in stages.values()
                if kind in s and "READY" in s
            ]
        )

    return dict(
        orders=len(stages),
        paid=sum("PAID" in s for s in stages.values()),
        delivered=sum("DELIVERED" in s for s in stages.values()),
        peak_load=peak,
        assignment_conflicts=conflicts,
        capacity_violations=overloads,
        first_offer_seconds=duration("OFFERED"),
        assignment_seconds=duration("ASSIGNED"),
    )
