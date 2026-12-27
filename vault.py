"""Persist a consistent portable checkpoint without blocking the HTTP event loop."""

import base64, json, zlib, os, time, logging, threading, hashlib, hmac
import httpx
from store import db, connect, transaction

# Exclude the public showcase. Rebuild the spatial index from the restored actors.
tables = {
    "pools": "1",
    "actors": "id not in (select actor from sandbox)",
    "orders": "restaurant_id not in (select actor from sandbox)",
    "payments": "exists(select 1 from orders o where o.id=order_id and o.restaurant_id not in (select actor from sandbox))",
}
for name in ("jobs", "attempts", "offers"):
    tables[name] = tables["payments"]
for name in ("audit", "latency", "failures"):
    tables[name] = tables["payments"].replace("order_id", f"{name}.oid")


def dump(d, key, capture=None):
    d.execute("begin")
    try:
        rows = {
            t: [list(r) for r in d.execute(f"select * from {t} where {condition}")]
            for t, condition in tables.items()
        }
    finally:
        d.rollback()
    if capture is not None:
        capture.update(rows)
    return pack(key, rows)


def pack(key, rows):
    blob = zlib.compress(json.dumps(rows, separators=(",", ":")).encode(), 3)
    return (
        hmac.digest(key, blob, "sha256").hex() + "." + base64.b64encode(blob).decode()
    )


def unpack(key, payload):
    sig, b64 = payload.split(".", 1)
    blob = base64.b64decode(b64, validate=True)
    if not hmac.compare_digest(sig, hmac.digest(key, blob, "sha256").hex()):
        raise ValueError("Invalid checkpoint")
    return json.loads(zlib.decompress(blob))


def indexed(rows):
    return {
        t: {tuple(r[: 2 if t == "attempts" else 1]): r for r in data}
        for t, data in rows.items()
    }


def replay(key, payload):
    base, *updates = payload.split("\n")
    data = indexed(unpack(key, base))
    data.setdefault("pools", {})  # Pre-isolation checkpoints
    previous = base
    for update in updates:
        patch = unpack(key, update)
        if patch["parent"] != hashlib.sha256(previous.encode()).hexdigest():
            raise ValueError("Checkpoint sequence mismatch")
        for t, (removed, changed) in patch["tables"].items():
            for ident in removed:
                del data[t][tuple(ident)]
            data[t].update(indexed({t: changed})[t])
        previous = update
    return {t: list(items.values()) for t, items in data.items()}


def restore(d, key, payload):
    rows = replay(key, payload)
    with transaction(d):
        if d.execute("select 1 from actors limit 1").fetchone():
            raise ValueError("Refusing to overwrite local state")
        for t in tables:
            if t == "audit":
                d.execute(
                    "delete from audit"
                )  # rows inserted by order creation trigger
            if rows[t]:
                placeholders = ",".join("?" for col in rows[t][0])
                d.executemany(f"insert into {t} values ({placeholders})", rows[t])
        d.execute(
            "insert into geo select rowid,lat,lat,lng,lng from actors where role='rider' and seen>0"
        )


tracked = dict(
    pools="actor", actors="id", orders="id", payments="id", audit="seq", latency="oid"
)


class Vault:
    def __init__(self):
        self.config = os.getenv("TOMATO_VAULT", "")
        self.status = "local"
        self.revision = 0
        self.stop = threading.Event()
        self.stale = threading.Event()
        self.previous = None
        self.last_ok = None
        self.last_remote = 0.0
        self.wake = threading.Event()
        self.pending = []
        self.lock = threading.Lock()
        self.baseline = None
        self.client = None

    async def confirmed(self):
        if self.stale.is_set():
            return False
        if not self.config:
            return True
        import asyncio

        loop = asyncio.get_running_loop()
        future = loop.create_future()
        with self.lock:
            self.pending.append((loop, future))
        self.wake.set()
        try:
            return await asyncio.wait_for(future, 12)
        except asyncio.TimeoutError:
            return False

    @staticmethod
    def resolve(future, ok):
        if not future.done():
            future.set_result(ok)

    def rpc(self, probe=False, **args):
        response = self.client.post(
            self.url
            + "/rest/v1/rpc/"
            + (
                "tomato_revision"
                if probe
                else "tomato_commit" if "changes" in args else "tomato_checkpoint"
            ),
            headers={"apikey": self.public},
            json=dict(passphrase=self.key, **args),
            timeout=8,
        )
        response.raise_for_status()
        return response.json()

    def start(self):
        if not self.config:
            return
        self.url, self.public, self.key = self.config.strip().split("|")
        if not self.url.startswith("https://") or len(self.key) < 32:
            raise ValueError("Invalid vault settings")
        self.client = httpx.Client(timeout=8)
        state = self.rpc()
        self.last_remote = time.monotonic()
        self.revision = state["revision"]
        self.previous = state["payload"]
        if self.previous:
            restore(db, self.key.encode(), self.previous)
            self.watch(db)
            self.baseline = indexed(replay(self.key.encode(), self.previous))
        self.status = "connected"
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def watch(self, d):
        # Triggers run in the writer's transaction. Acknowledge only through
        # the sequence captured by the same read snapshot as the row values.
        d.execute(
            "create table if not exists dirty(seq integer primary key autoincrement, tbl text, ident)"
        )
        d.execute("create index if not exists dirty_table on dirty(tbl,seq)")
        for t, col in tracked.items():
            for op, ref in [("insert", "new"), ("update", "new"), ("delete", "old")]:
                d.execute(
                    f"""create trigger if not exists dirty_{t}_{op} after {op} on {t}
                begin insert into dirty(tbl,ident) values('{t}',{ref}.{col}); end"""
                )

    def capture(self, d, full):
        d.execute("begin")
        try:
            seq = d.execute("select max(seq) from dirty").fetchone()[0]
            rows = {}
            removed = {}
            for t, condition in tables.items():
                if t == "jobs":
                    # An empty poll only moves the next wake-up. Restore such
                    # jobs immediately, preserving real deadlines and backoff.
                    rows[t] = [list(r) for r in d.execute(f"""select order_id,
                      case when exists(select 1 from offers f where f.order_id=jobs.order_id)
                      or exists(select 1 from failures f where f.oid=jobs.order_id)
                      then due else 0 end from jobs where {condition}""")]
                    continue
                if full or t not in tracked:
                    values = d.execute(f"select * from {t} where {condition}")
                    rows[t] = [list(r) for r in values]
                    continue
                col = tracked[t]
                keys = {
                    (r[0],)
                    for r in d.execute("select ident from dirty where tbl=?", (t,))
                }
                if not keys:
                    continue
                # Force indexed lookups on changed primary keys only.
                values = d.execute(
                    f"""select * from {t} where {col} in
                    (select ident from dirty where tbl=?) and {condition}""",
                    (t,),
                )
                rows[t] = [list(r) for r in values]
                removed[t] = keys.intersection(self.baseline[t]) - {
                    (r[0],) for r in rows[t]
                }
            return seq, indexed(rows), removed
        finally:
            d.rollback()

    def flush(self, d):
        if self.baseline is None:
            self.watch(d)
        full = (
            self.baseline is None
            or self.previous.count("\n") >= 48
            or len(self.previous) >= 4000000
        )
        seq, changed, removed = self.capture(d, full)
        delta = {}
        for t, new in changed.items():
            old = self.baseline[t] if self.baseline else {}
            gone = removed.get(t)
            if gone is None:
                gone = old.keys() - new.keys()
            updates = [r for i, r in new.items() if old.get(i) != r]
            if gone or updates:
                delta[t] = [list(gone), updates]
        if delta or full:
            key = self.key.encode()
            if full:
                payload = wire = pack(
                    key, {t: list(values.values()) for t, values in changed.items()}
                )
            else:
                parent = self.previous.rsplit("\n", 1)[-1]
                patch = pack(
                    key,
                    {
                        "parent": hashlib.sha256(parent.encode()).hexdigest(),
                        "tables": delta,
                    },
                )
                wire = "+" + patch
                payload = self.previous + "\n" + patch
            try:
                result = self.rpc(
                    expected=self.revision,
                    body=wire,
                    changes=delta.get("orders", [[], []])[1],
                    receipts=delta.get("payments", [[], []])[1],
                )
            except Exception:
                state = self.rpc()
                if state["payload"] != payload:
                    if state["revision"] > self.revision:
                        self.stale.set()
                    raise
                result = state
            self.last_remote = time.monotonic()
            self.revision = result["revision"]
            self.previous = payload
            if full:
                self.baseline = changed
            else:
                for t, (gone, updates) in delta.items():
                    for ident in gone:
                        self.baseline[t].pop(ident, None)
                    self.baseline[t].update(changed[t])
        elif self.config and time.monotonic() - self.last_remote >= 60:
            remote = self.rpc(probe=True)["revision"]
            if remote != self.revision:
                if remote > self.revision:
                    self.stale.set()
                raise RuntimeError("Remote revision mismatch")
            self.last_remote = time.monotonic()
        if seq is not None:
            d.execute("delete from dirty where seq<=?", (seq,))
        self.status = "connected"
        self.last_ok = time.time()

    def loop(self):
        d = connect()
        while True:
            self.wake.wait(5)
            ending = self.stop.is_set()
            if not ending:
                time.sleep(0.060)
            with self.lock:
                self.wake.clear()
                batch, self.pending = self.pending, []
            ok = True
            try:
                if self.stale.is_set():
                    self.status = "degraded"
                    ok = False
                else:
                    self.flush(d)
            except Exception as e:
                ok = False
                self.status = "degraded"
                logging.error("Checkpoint unavailable (%s)", type(e).__name__)
            for loop, future in batch:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(self.resolve, future, ok)
            if ending:
                break
        d.close()
        self.client.close()

    def close(self):
        if self.config:
            self.stop.set()
            self.wake.set()
            self.thread.join(10)
