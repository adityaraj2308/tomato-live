# Tomato Live

[Operations dashboard](https://tomato-live-4xln.onrender.com/) | [Verification report](VERIFICATION.md) | [Code walkthrough](WALKTHROUGH.md) | [Live API](https://tomato-live-4xln.onrender.com/docs) | [Dispatch lab](https://tomato-live-4xln.onrender.com/demo) | [Health](https://tomato-live-4xln.onrender.com/health)

**Check the live build.** Run the [dispatch lab](https://tomato-live-4xln.onrender.com/demo). It checks the 120-second limit, verifies delivery, payment, conflicting assignments and capacity against server events, and offers a JSON report with median, p95 and p99 times. The [verification report](VERIFICATION.md) separates measurements by release.

**Try it in a minute.** Open the dispatch lab, select **Track two orders**. Default runs use short-lived practice credentials scoped to the new customer. For official webhook testing enter the evaluation key under advanced settings. The browser signs synthetic payments locally using Web Crypto. It tests idempotency, payment enforcement, a forged signature, a replay, duplicate acceptance, routing and authenticated SSE. The 300-order option drives real HTTP traffic. Only run it against your own evaluation instance.

A single-city delivery API with an asynchronous dispatch queue, signed mock payments and authenticated live tracking. Interactive API at [/docs](http://localhost:8000/docs). The root opens the fleet dashboard. See [architecture](ARCHITECTURE.md) for invariants and trade-offs.

## Run locally

Use Python 3.11 with SQLite R*Tree. In PowerShell, run these commands from the project directory.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
$env:JWT_SECRET = python -c "import secrets; print(secrets.token_hex(32))"
$env:WEBHOOK_SECRET = python -c "import secrets; print(secrets.token_hex(32))"
$env:ENABLE_EVAL = "true"
python -m uvicorn main:app --port 8000
```

Environment variables are read directly. See [.env.example](.env.example). For Docker, fill a private .env and run `docker build -t tomato .` then `docker run --env-file .env -p 8000:8000 tomato`. Use a mounted writable volume and DB_PATH inside it for persistent deployments.

## Exercise the contract

1. POST /api/eval/actors with `{"riders":2,"restaurants":1,"customers":1,"near":{"lat":19,"lng":73},"rider_capacity":2}`. This unauthenticated test hook is disabled unless ENABLE_EVAL=true. Use only synthetic data. Use each returned JWT as `Authorization: Bearer TOKEN`. Tokens last 24 hours. Admin tokens are operator-only, minted locally with `python -c "from main import token; print(token('ops','admin'))"` using the server environment.
2. Each rider sends POST /api/riders/{id}/location with `{"lat":19.001,"lng":73}` every five seconds. The first ping activates the rider.
3. As customer POST /api/orders with Idempotency-Key (any unique nonempty string) and `{"restaurant_id":"SHOP_ID","items":[{"name":"Dosa","quantity":2,"price":75}],"delivery_location":{"lat":19.02,"lng":73}}`. A positive total can replace items. Dropoff defaults to customer coordinates. Reusing a key returns the current order or 409 for a changed payload. Prices are mock inputs.
4. POST /api/payments/webhook with `{"id":"evt1","type":"payment.succeeded","data":{"order_id":"ORDER_ID","amount":150}}`. Sign the exact bytes as shown in [simulate.py](simulate.py). Send X-Signature with t=unix_seconds,v1=hex HMAC-SHA256 of timestamp, dot and raw body. Five-minute tolerance. Replays return 409 without side effects. Payment unlocks restaurant acceptance.
5. Restaurant sends POST /api/orders/{id}/status with `{"status":"ACCEPTED"}`, then READY. Rider polls GET /api/riders/{id}/offers and POSTs /api/riders/{id}/offers/{offerId}/accept without a body. Only the assigned rider or admin advances to PICKED_UP then DELIVERED. Customers may cancel PLACED orders. Restaurants and admins may cancel before pickup using CANCELLED. No real money or refunds.
6. Read GET /api/orders/{id}. For SSE use `curl -N -H "Authorization: Bearer TOKEN" https://HOST/api/orders/ORDER_ID/track`. Each data frame is a full order snapshot. Use fetch streaming for browser bearer headers. A null ETA means insufficient fresh data. Reconnect for the latest snapshot.
7. Customer or admin sends POST /api/support/ask with `{"order_id":"ORDER_ID","question":"Why is it late?"}`. A small local naive Bayes model distinguishes tracking and delay questions. Python tools fetch authorized facts and classify the current stage for ops. Responses are templated. There is no hosted LLM or inference of traffic conditions.

Errors use `{"error":{"code":409,"message":"..."}}`. Per-minute limits are 3,000 authenticated calls per subject and 120 seed calls per client host per process.

## Verification and status

- `python -m unittest -v` runs [integration tests](tests.log) covering competing requests, authorization, stale GPS, payment rejection, expiry, cancellation, ETA and terminal SSE.
- `python benchmark.py` runs [300 orders](benchmark.log) through in-process ASGI with a real worker and isolated database. Includes pickup, five-second moving GPS updates and delivery. No network latency is included.
- `python simulate.py` runs 200 orders against a fresh running instance with 100 riders. Set BASE_URL and WEBHOOK_SECRET in the simulator shell. Optional first argument overrides order count. Use a clean instance so unrelated riders cannot take offers.
- GET /api/riders/{id}/route gives the authenticated rider a stop list with cumulative ETAs and estimated distance savings for two deliveries. Recommendations do not override the order state machine.
- GET /api/admin/dispatch shows queue pressure, dispatch radius, online riders, open offers and stage counts. Five unoffered jobs expand the search from RADIUS_KM (5) to SURGE_RADIUS_KM (8). This single-city heuristic retains nearest-first selection.
- Tests include a capacity reduction between offer and acceptance, route privacy, queue pressure, bounded stream cleanup and rate limiting. Local results do not predict network throughput.

## Free demo deployment

Use render.yaml as a Render Blueprint with this public repository. Enter the evaluation WEBHOOK_SECRET from the brief when prompted. JWT_SECRET is generated automatically. Verify /health and /docs and run the simulator. The local file can reset on sleep or restart. Configure the PostgreSQL checkpoint below for recovery. Seed fresh actors for each session. This configuration is for evaluation only. Never use the shared test secret or public actor factory for real customers.

## AI usage log

Codex generated the FastAPI implementation, queue and spatial queries, classifier, simulator, tests, deployment files and documentation from the supplied problem statement. Local test runs informed fixes to SQLite thread handling and the isolated benchmark transport. The runtime intent model is trained from the short examples in support.py.


Codex also implemented the route planner, surge policy, event-driven tracking, operational evidence tools, browser lab and expanded tests.

## Operations dashboard and simulator

Open / for a street map with schematic fallback, dark mode with pan, zoom and selectable routes, order timeline, riders, analytics and support. Public data comes from a shared synthetic fleet. Its six riders use isolated dispatch candidates and never compete for evaluator orders. No privileged token is sent to the browser. The dashboard polls every two seconds. Customer tracking at /api/orders/{id}/track streams SSE. /demo runs a separate, signed browser simulation using the key in the brief. /docs remains public.

## Recovery and monitoring

- GET /api/orders/{id}/history returns the authorized order timeline. Audit triggers run in the same transaction as the state change.
- A stale rider before pickup loses access and the order returns to the queue. After pickup, retain custody and hide stale GPS. Each dispatch failure backs off for 1, 2, 4 and 8 seconds. On the fifth exception, an admin can review dead_letters via /api/admin/dispatch and POST /api/admin/retry/{id}. Lack of riders is a normal retry.
- Assignment latency percentiles use nearest rank on recent samples. The public view measures only its own last 80 orders. Server logs include a request ID, path template, status and timing for slow requests, acceptances and errors. Request bodies are capped at 64 KiB.
- SSE clients can supply Last-Event-ID. Up to 64 snapshots per order and 2,048 order histories stay in memory. Older cursors and process changes fall back to the current snapshot.
- Optional TOMATO_VAULT format is https://PROJECT.supabase.co|PUBLISHABLE_KEY|RANDOM_SERVER_PASSPHRASE. In a dedicated PostgreSQL project install checkpoint.sql after replacing the placeholder with the hex SHA256 digest of a private random passphrase. Then run ledger.sql followed by revision.sql in the same project. For an existing ledger installation apply only revision.sql before upgrading to 4.1. Do not commit actual credentials. Use a fresh DB_PATH for each ephemeral host startup. Check /health for storage and revision. PostgreSQL stores signed, compressed state. SQLite remains the live transactional database. The showcase is excluded.
- Run only one writer. A separate thread snapshots every five seconds for background activity, on critical requests and on normal shutdown. Abrupt termination can lose unflushed changes. Revision conflicts block API traffic on the stale process. The Docker entry point on Render drains that process and reloads the signed checkpoint into a fresh local file. Other installations fail closed and require a fresh DB_PATH. A full vault outage can block cold start. This design has a 12 MB encoded checkpoint limit and is intended for evaluation, not long-term archival.
- CI definition in .github/workflows/verify.yml runs integration tests, the ASGI benchmark and a Docker build. Local checks use an isolated database and explicitly disable the remote vault.

Codex implemented the synthetic fleet and dashboard, replay, recovery, checkpoint integration, operational monitoring and additional tests. The earlier public benchmark in VERIFICATION.md identifies its exact release.

## Final release notes and AI usage

Codex added the PostgreSQL ledger, practice lab, map, support tools and regression tests. The dashboard uses precomputed Bengaluru routes from [Project OSRM](https://project-osrm.org/) with data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright) under ODbL. The simulation accelerates movement. Ordinary tracking uses distance estimates without live traffic. The browser can use an already installed LanguageModel to select a support intent. The server provides fallback classification and all order evidence.

## Checking the limits

The dispatch lab starts its clock before bootstrap. The 300-order run passes only with 300 unique assignments, 300 completed deliveries, no rider over capacity and elapsed time strictly below 120 seconds. Its 100 riders send GPS every five seconds. The default grouped transport sends up to 48 independent operations per HTTP envelope. Uncheck grouping for individual HTTP requests. The two-order SSE test always uses individual requests. Report each transport separately. The local benchmark uses in-process ASGI and excludes external storage latency.

The lab batch endpoint is gated by ENABLE_EVAL and limited to 600 envelopes per IP per minute. It forwards only allowlisted paths and headers. Each operation checks normal JWT or payment signatures and actor budgets. The maximum request body is 64 KiB. Offers expire after 30 seconds and locations go offline at 60 seconds. The standard radius is 5 km, expanding to 8 km during surge. The payment timestamp tolerance is 300 seconds. Lab practice credentials expire after five minutes.

## Monitoring and release 4.1

Use GET or HEAD /health for worker and storage readiness. A degraded writer returns HTTP 503. When idle the checkpoint thread checks the remote revision once per minute. The homepage also supports HEAD. The free service can take time to start. Monitoring cannot guarantee availability.

Codex added practice fleet isolation, read-only checkpoint probes, conflict recovery, response schemas, pending-offer route checks, decimal line-item rounding and new regression tests. Delay answers use recorded stage durations and offer counts. A missing promised time remains unknown. The practice lab uses separate customer, restaurant and rider pools. The official evaluator endpoints still use the shared rider fleet.

GET /api/lab/report requires a customer bearer token and ENABLE_EVAL. It reconstructs that customer's most recent 300 orders in audit sequence, including reservations that became assignments and releases. Peak load is scoped to those orders. The database capacity trigger independently checks every active order of a rider. The simulator times bootstrap through all deliveries, excluding the final audit request. Exports contain aggregate metrics without bearer tokens or payment keys.
