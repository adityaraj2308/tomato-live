"""One bounded, latest-value stream per subscriber, on the API event loop."""

import asyncio, json, time
from collections import defaultdict
from contextlib import asynccontextmanager

listeners = defaultdict(set)


def notify(oid):
    for queue in listeners.get(oid, ()):
        if queue.full():
            queue.get_nowait()
        queue.put_nowait(True)


async def frames(oid, expires, read):
    q = asyncio.Queue(maxsize=1)
    listeners[oid].add(q)
    last = None
    try:
        while time.time() < expires:
            data = read()
            if data != last:
                yield "data: " + json.dumps(data) + "\n\n"
                last = data
            if data["status"] in ("CANCELLED", "DELIVERED"):
                return
            timeout = min(15, expires - time.time())
            if data["location"]:
                timeout = min(timeout, data["location"]["seen"] + 60 - time.time())
            try:
                await asyncio.wait_for(q.get(), max(0.01, timeout))
            except asyncio.TimeoutError:
                yield ": heartbeat\n\n"
    finally:
        listeners[oid].discard(q)
        if not listeners[oid]:
            listeners.pop(oid, None)
