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

READY and job insertion commit together. Every 100 ms the worker checks due jobs in batches of up to 100. An R-tree bounding box narrows the search before exact Haversine ranking within 5 km. Only pings younger than 60 seconds qualify. Active deliveries plus unexpired reservations must fit. With no candidates, retry after one second and begin another pass.

Only one offer exists per order. Its 30-second expiry also schedules the next search. Even if the worker stalls, acceptance checks the clock after taking the write lock. A late or repeated request gets 409. The worker skips previous recipients when another candidate is available. Acceptance rechecks load and freshness, conditionally updates an unassigned READY row, then clears the job and offers atomically. Cancellation uses the same lock. Delivered and cancelled orders immediately stop consuming capacity.

Tracking reads the latest snapshot every 400 ms, coalescing rapid changes. It emits heartbeats after 15 seconds and stops on terminal states. ETA uses straight-line distance via pickup, a 1.2 road multiplier, 20 km/h and two minutes for pickup. Stale GPS hides the position. An offline assigned rider is not silently replaced after custody may have changed.

## Scale limits

100 riders at five-second intervals average 20 location writes/s. Storage grows with riders instead of ping count. A single writer and per-subscriber polling eventually become bottlenecks. For sustained city traffic, partition by zone, move transactional state to PostgreSQL with row locks, use Redis GEO with freshness checks, and fan out committed updates through a broker. Add retention, real catalog pricing, integer minor units, backups and operator recovery for stalled deliveries before production.

