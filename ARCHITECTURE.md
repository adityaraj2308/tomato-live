# Dispatch and tracking

```mermaid
flowchart TD
  A[Customer and restaurant] --> B[FastAPI orders]
  P[Payment provider] --> H[Signature verification]
  H --> D[(SQLite WAL)]
  B --> D
  B --> Q[Transactional jobs table]
  Q --> W[Dispatch worker thread]
  R[Rider GPS] --> G[R-tree and latest ping]
  G --> W
  W --> F[Timed offers]
  F --> C[Accept transaction]
  C --> D
  D --> S[SSE snapshots]
  G --> S
  D --> T[Support tools]
```

All tables share one database file. Run one Uvicorn process. The HTTP event loop uses one connection and never awaits inside a transaction. The worker has its own connection. BEGIN IMMEDIATE serializes changes across both. WAL permits concurrent readers.

| Relation | Key and purpose |
| --- | --- |
| actors, geo | Actor ID and spatial row ID. Only the last coordinate and server receipt time survive. |
| orders | Order ID, ownership, payment flag, destination, state, nullable rider and unique customer/key pair with payload digest. |
| payments | Unique event and unique order prevent a second application. |
| jobs | One due timestamp per ready unassigned order. Indexed by due time. |
| offers | Unique order, opaque offer ID, rider, expiry. Live offers reserve capacity. |
| attempts | Order and rider pairs skipped until candidates run out. |

## Walkthrough

READY and job insertion commit together. Every 100 ms the worker checks due jobs in batches of up to 100. An R-tree bounding box narrows the search before exact Haversine ranking within 5 km. When at least five jobs lack a live offer, search expands to 8 km. Recompute pressure on each job to shrink the radius when the backlog clears. A SQLite trigger independently rejects reassignment and over-capacity writes. Only pings younger than 60 seconds qualify. Active deliveries plus unexpired reservations must fit. With no candidates, retry after one second and begin another pass.

Only one offer exists per order. Its 30-second expiry also schedules the next search. Even if the worker stalls, acceptance checks the clock after taking the write lock. A late or repeated request gets 409. The worker skips previous recipients when another candidate is available. Acceptance rechecks load and freshness, conditionally updates an unassigned READY row, then clears the job and offers atomically. Cancellation uses the same lock. Delivered and cancelled orders immediately stop consuming capacity.

After a payment, status, assignment or GPS commit, the API wakes affected subscribers. Each stream has one pending notification slot. A slow reader receives current state instead of an unbounded backlog. Reconnects read the database. A timer wakes at GPS expiry. It emits heartbeats after 15 seconds and stops on terminal states. ETA uses straight-line distance via pickup, a 1.2 road multiplier, 20 km/h and two minutes for pickup. Stale GPS hides the position. GPS silence before pickup revokes assignment and queues a replacement atomically. Once picked up, custody is retained.

## Scale limits

100 riders at five-second intervals average 20 location writes/s. Storage grows with riders instead of ping count. A single writer and per-subscriber serialization eventually become bottlenecks. For sustained city traffic, partition by zone, move transactional state to PostgreSQL with row locks, use Redis GEO with freshness checks, and fan out committed updates through a broker. Add retention, real catalog pricing, integer minor units, backups and operator recovery for stalled deliveries before production.


## Two-order routing

For two accepted jobs, enumerate at most 24 permutations, discarding any drop before its pickup. Already picked-up jobs have no pickup stop. Score legal paths by travel time and pickup service time, sharing a handoff when consecutive pickups are within 25 metres. Use distance as a tiebreaker. Compare against the shorter of the two sequential plans. Expose the itinerary only to the assigned rider. Customers see only their own drop ETA. Above two jobs the planner falls back to sequential service to bound CPU usage.

## Recovery boundary

Jobs and deadlines survive a process restart with the same database. The free evaluation host can discard the file on spin-down or deploy. The optional Supabase PostgreSQL checkpoint restores evaluated orders, actors, jobs, payments, audit and latency. It is asynchronous, so strict zero-loss operation would require a durable transactional primary. One process is required for the in-memory notification and rate-limit state.

## Failure boundaries

One worker takes a savepoint per job. A failing dispatch rolls back the partial offer and records its retry separately within the outer transaction. The recovery scan and acceptance share the same writer lock as pickup. The detour check skips a candidate whose one existing assignment would cause either delivery to exceed its solo ETA by over eight minutes. Concurrent outstanding reservations are not yet assigned trips and may be paired before this check can compare them.

A bounded replay cache stores committed snapshots for SSE resume. Per-subscriber wakeups still coalesce. The dashboard uses a separate synthetic customer, rider and restaurant group with server-side credentials. Only synthetic order records are available from the public showcase endpoints.

The checkpoint reader captures all application tables under one SQLite read transaction, omits the public showcase and signs the compressed JSON. A restricted PostgreSQL function checks the server credential and compares the expected revision before changing the checkpoint. Restore verifies the signature, refuses to overwrite existing actors, and rebuilds the spatial index. A pause or network outage increases the recovery window.

## Ledger and acknowledgement boundary

With TOMATO_VAULT enabled, the request middleware waits for confirmation of critical mutations. A background thread groups writes and sends a signed snapshot or chained row changes plus order and payment changes to tomato_commit. The worker compacts after 48 updates or 4 MB. PostgreSQL updates the revision and private relational tables atomically. SQLite remains the single live writer and spatial index. Local reads can observe pending changes. A 503 can mean an uncertain commit, so retry with the same idempotency key or check order state. GPS and worker changes between flushes may be lost on abrupt shutdown. Practice credentials expire and are excluded from restore.

### Incremental recovery writes

SQLite triggers record changed keys for actors, orders, payments, audit and latency inside the writer transaction. The checkpoint thread reads through a sequence number from a consistent snapshot, compares the small live queue tables and signs the changes. It clears journal entries only through the captured number after confirmation. Concurrent writes remain for the next flush. Full compaction retains the existing signed restore format. The browser can group requests into an HTTP envelope. Each operation runs independently through the FastAPI middleware and endpoints and waits for its usual confirmation.

## Deployment handover and monitoring

Only one process serves operational writes. Each remote commit compares the expected revision. An ambiguous response is reconciled against the signed payload. A higher conflicting revision fences the stale process, returns 503 for API traffic and triggers a graceful drain. On Render, serve.py starts a fresh interpreter with a separate ephemeral database and restores the winning checkpoint. A transient outage alone never triggers that replacement. A read-only revision probe runs after a minute without a remote write. Empty dispatch retries restore as immediately eligible jobs, while offer deadlines and error backoff remain durable.

Practice actors share a pool only within their run. Both spatial candidates and surge counts are scoped by pool. The public showcase remains isolated. A pending first offer is included in the eight-minute detour check for a second order. Customer reports use audit sequence rather than wall-clock ordering to calculate simultaneous loads, and use event timestamps for READY-to-offer and READY-to-accept intervals.
