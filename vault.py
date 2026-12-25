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


def dump(d, key):
    d.execute("begin")
    try:
        rows = {
            t: [list(r) for r in d.execute(f"select * from {t} where {condition}")]
            for t, condition in tables.items()
        }
    finally:
        d.rollback()
    blob = zlib.compress(json.dumps(rows, separators=(",", ":")).encode(), 3)
    return (
        hmac.digest(key, blob, "sha256").hex() + "." + base64.b64encode(blob).decode()
    )


def restore(d, key, payload):
    sig, b64 = payload.split(".", 1)
    blob = base64.b64decode(b64, validate=True)
    if not hmac.compare_digest(sig, hmac.digest(key, blob, "sha256").hex()):
        raise ValueError("Invalid checkpoint")
    rows = json.loads(zlib.decompress(blob))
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

    def rpc(self, **args):
        response = httpx.post(
            self.url + "/rest/v1/rpc/tomato_checkpoint",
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
        state = self.rpc()
        self.revision = state["revision"]
        self.previous = state["payload"]
        if self.previous:
            restore(db, self.key.encode(), self.previous)
        self.status = "connected"
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def flush(self, d):
        payload = dump(d, self.key.encode())
        if payload != self.previous:
            try:
                result = self.rpc(expected=self.revision, body=payload)
            except Exception:
                state = self.rpc()
                if state["payload"] != payload:
                    raise
                result = state
            self.revision = result["revision"]
            self.previous = payload
        self.status = "connected"
        self.last_ok = time.time()

    def loop(self):
        d = connect()
        while True:
            ending = self.stop.wait(10)
            try:
                self.flush(d)
            except Exception as e:
                self.status = "degraded"
                logging.error("Checkpoint unavailable (%s)", type(e).__name__)
            if ending:
                break
        d.close()

    def close(self):
        if self.config:
            self.stop.set()
            self.thread.join(10)
