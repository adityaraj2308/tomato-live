"""Post-commit snapshots and bounded per-order replay within one API process."""

import asyncio, json, time
from collections import defaultdict, OrderedDict, deque
from itertools import count
from uuid import uuid4

listeners = defaultdict(set)
history = OrderedDict()
epoch = uuid4().hex[:12]
seq = count(1)


def notify(oid):
    for q in listeners.get(oid, ()):
        if not q.full():
            q.put_nowait(True)


def record(oid, data):
    log = history.setdefault(oid, deque(maxlen=64))
    if not log or log[-1][1] != data:
        log.append((f"{epoch}-{next(seq)}", data))
    history.move_to_end(oid)
    if len(history) > 2048:
        history.popitem(last=False)
    return log


async def frames(oid, expires, read, cursor=None):
    q = asyncio.Queue(maxsize=1)
    listeners[oid].add(q)
    try:
        while time.time() < expires:
            data = read()
            events = list(record(oid, data))
            start = next(
                (i + 1 for i, (key, _) in enumerate(events) if key == cursor),
                len(events) - 1,
            )
            for key, item in events[start:]:
                cursor = key
                yield "data: " + json.dumps(item) + "\nid: " + key + "\nretry: 1500\n\n"
            if data["status"] in ("CANCELLED", "DELIVERED"):
                return
            delay = min(15, expires - time.time())
            if data["location"]:
                delay = min(delay, data["location"]["seen"] + 60 - time.time())
            try:
                await asyncio.wait_for(q.get(), max(0.01, delay))
            except asyncio.TimeoutError:
                yield ": heartbeat\n\n"
    finally:
        listeners[oid].discard(q)
        if not listeners[oid]:
            listeners.pop(oid, None)
