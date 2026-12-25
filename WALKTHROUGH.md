# Tomato Live walkthrough

Use the code links to trace each answer, then explain the trade-off in your own words. The [live lab](https://tomato-live-4xln.onrender.com/demo) is a reproducible example. Use only the mock evaluation key.

## First five minutes · trace a delivery

1. In [main.py](main.py) follow create, pay and change. A customer key plus request digest handles retries. The payment signature covers the exact raw bytes. A different serialization of the same JSON needs a new signature. A payment event and the paid flag commit together.
2. READY and its job are one transaction. If the process dies before commit, neither change survives. After commit, a restarted worker can find the job if the disk survives. The HTTP handler never selects the rider.
3. In [store.py](store.py) inspect worker and dispatch. The worker has a separate connection. Every 100 ms it checks for work. It locks and re-reads the next due job before acting. An offer reserves one slot and moves the job deadline forward 30 seconds.
4. In main.py inspect accept. Assignment keeps the order READY until physical pickup. Completion frees the slot because the load query counts only assigned READY and PICKED_UP orders.

## Minutes 5–10 · reason through the races

**Two clients accept the same offer at once.** SQLite grants one write lock. The winner checks the offer and conditionally updates the unassigned row. Clearing the offer and committing assignment are atomic. The other request finds no live offer and receives 409. See test_race in [test_api.py](test_api.py).

**Two valid offers compete for the last slot.** Reservations normally prevent this. test_competing_offers_at_capacity deliberately lowers capacity after reservation. Acceptance reads the load while holding the lock. A database trigger also guards rider changes. The second writer sees a full rider.

**The rider taps accept at second 31 while the worker is delayed.** Acceptance uses expires greater than server time after acquiring the lock. The request loses even if the old offer row still exists. The next worker pass excludes that rider until the candidate set is exhausted. An offer ID is never reused.

**Cancellation races with pickup.** Both transitions read the current state inside the write transaction. Pickup first prevents cancellation. Cancellation first removes pending work and makes pickup illegal.

## Minutes 10–15 · location and streaming

- 100 riders at five-second intervals generate 20 writes per second on average. 10,000 riders would generate 2,000 per second. The second number is arithmetic, not a measured capacity.
- locate updates the latest point and the spatial index together. Bounding boxes yield candidates, then exact great-circle distance filters and ranks them. Server receipt time controls the 60-second freshness cutoff.
- [stream.py](stream.py) keeps one pending wakeup per subscriber. A slow connection can miss intermediate states but receives the current snapshot. Reconnection also gets a snapshot. The timer handles GPS silence even if no more pings arrive.
- [routing.py](routing.py) checks at most 24 permutations for two orders and rejects any drop before its pickup. A 1 km leg takes 216 seconds under the 1.2 distance factor at 20 km/h. Adjacent pickups within 25 m share a handoff. This is an estimate without real traffic data.

## Minutes 15–20 · limitations and design choices

- Demand is city-wide. At five waiting jobs the search expands to 8 km. The closest eligible rider still wins. A zoned policy would avoid one neighbourhood changing another's radius.
- [support.py](support.py) classifies question intent with naive Bayes. Authorized database tools provide the facts. An outstanding offer supports a dispatch explanation. GPS silence cannot establish an accident or traffic delay.
- Rate limits are per process and fixed window. A shared deployment would need centralized counters and pub/sub. A single SQLite writer keeps the race argument simple but limits concurrent writes. An external transactional database with row locks, an outbox and a spatial cache is the next step.
- The free host can lose data on restart. The database queue protects against a worker crash on surviving storage. The PostgreSQL checkpoint restores the last saved state after storage loss. Writes since that checkpoint can be lost.
- Distinguish the local ASGI benchmark from the browser test. The browser includes network latency. Neither is the competition's private simulator.

