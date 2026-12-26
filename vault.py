"""Persist a consistent portable checkpoint without blocking the HTTP event loop."""

import base64, json, zlib, os, time, logging, threading, hashlib, hmac
import httpx
from store import db, connect, transaction

# Exclude the public showcase. Rebuild the spatial index from the restored actors.
tables = {
    "actors": "id not in (select actor from sandbox)",
    "orders": "restaurant_id not in (select actor from sandbox)",
    "payments": "order_id in (select id from orders where restaurant_id not in (select actor from sandbox))",
}
for name in ("jobs", "attempts", "offers"):
    tables[name] = tables["payments"]
for name in ("audit", "latency", "failures"):
    tables[name] = tables["payments"].replace("order_id", "oid")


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


class Vault:
    def __init__(self):
        self.config = os.getenv("TOMATO_VAULT", "")
        self.status = "local"
        self.revision = 0
        self.stop = threading.Event()
        self.previous = None
        self.last_ok = None
        self.wake = threading.Event()
        self.pending = []
        self.lock = threading.Lock()
        self.ledger = {}
        self.baseline = None
        self.receipts = set()
        self.client = None

    async def confirmed(self):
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

    def rpc(self, **args):
        response = self.client.post(
            self.url
            + "/rest/v1/rpc/"
            + ("tomato_commit" if "changes" in args else "tomato_checkpoint"),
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
        self.revision = state["revision"]
        self.previous = state["payload"]
        if self.previous:
            restore(db, self.key.encode(), self.previous)
        self.status = "connected"
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def flush(self, d):
        rows = {}
        payload = dump(d, self.key.encode(), rows)
        orders = {row[0]: row for row in rows["orders"]}
        changes = [row for oid, row in orders.items() if self.ledger.get(oid) != row]
        receipts = [r for r in rows["payments"] if r[0] not in self.receipts]
        current = indexed(rows)
        if current != self.baseline:
            wire = payload
            if (
                self.baseline is not None
                and self.previous.count("\n") < 48
                and len(self.previous) < 4000000
            ):
                delta = {}
                for t, new in current.items():
                    old = self.baseline[t]
                    if old != new:
                        delta[t] = [
                            list(old.keys() - new.keys()),
                            [r for i, r in new.items() if old.get(i) != r],
                        ]
                parent = self.previous.rsplit("\n", 1)[-1]
                patch = pack(
                    self.key.encode(),
                    {
                        "parent": hashlib.sha256(parent.encode()).hexdigest(),
                        "tables": delta,
                    },
                )
                if len(patch) < len(payload):
                    wire = "+" + patch
                    payload = self.previous + "\n" + patch
            try:
                result = self.rpc(
                    expected=self.revision,
                    body=wire,
                    changes=changes,
                    receipts=receipts,
                )
            except Exception:
                state = self.rpc()
                if state["payload"] != payload:
                    raise
                result = state
            self.revision = result["revision"]
            self.previous = payload
            self.baseline = current
            self.ledger = orders
            self.receipts.update(r[0] for r in receipts)
        self.status = "connected"
        self.last_ok = time.time()

    def loop(self):
        d = connect()
        while True:
            self.wake.wait(5)
            ending = self.stop.is_set()
            if not ending:
                time.sleep(0.035)
            with self.lock:
                self.wake.clear()
                batch, self.pending = self.pending, []
            ok = True
            try:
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
