# Verification by release

## Release 4.1

Run the dispatch lab for current server timings. Each fresh customer has a separate event report, downloadable after delivery. The 120-second test includes browser and service latency from bootstrap through delivery. The [test log](tests.log) and [in-process load result](benchmark.log) are local checks. GitHub Actions reruns tests, the benchmark and the container build.

## Release 045bc33

On the warm public deployment, two individual HTTP runs completed in 59.0 and 67.1 seconds. The grouped HTTP run took 57.8 seconds. Each used 300 orders, 100 riders and scoped practice payments. The browser observed zero duplicate assignments and peak capacity two. PostgreSQL recorded 300 distinct paid, delivered orders per run. These observations predate the 4.1 changes and do not predict a cold start.

## Historical verification report · 25 December 2026

Release [5fe8135](https://github.com/adityaraj2308/tomato-live/commit/5fe8135eed8f096d830c52052ef2f78390fbd61b) on a free Render Docker instance. Observations below come from the project's own simulator. They are not competition scores.

## Public HTTPS run

[Dispatch lab](https://tomato-live-4xln.onrender.com/demo) in Chrome, warm service, 100 synthetic riders of capacity two. The runner creates 300 orders with 24 concurrent producers. Each order uses the public create, signed payment, restaurant status, acceptance, pickup and delivery endpoints. Rider loops post moving locations and poll offers. Browser scheduling and network delays affect the ping interval. The elapsed time includes synthetic delivery delays.

| Browser observation | Elapsed |
| --- | ---: |
| 100 riders registered | 1.0 s |
| Order 50 reached READY | 13.6 s |
| Order 100 reached READY | 24.7 s |
| Order 150 reached READY | 36.6 s |
| Order 200 reached READY | 47.5 s |
| Order 250 reached READY | 58.3 s |
| Order 300 reached READY | 69.8 s |
| 300 assigned and delivered | **79.4 s** |

The runner observed no repeated order IDs on acceptance. The highest simultaneous load observed was two. It also checked assigned rider identity on delivery. The 120-second target had 40.6 seconds to spare in this run. This is a single observation without a cold start or competing benchmark.

## Two-order live trace

One rider, two orders, 19.8 seconds, 10 SSE frames. The route grouped both pickups before drop-offs. The planner estimated 2.2239 km saved against sequential trips. Sample ETA values changed from 384 to 360 to 240 to 0 seconds as simulated GPS and pickup state changed. Delivery ended the stream.

The browser also verified equal idempotent order IDs, rejection of unpaid acceptance, a forged signature (401), replay (409) and repeated offer acceptance (409). The support response reported READY and an open offer before rider acceptance. Run **Track two orders** to reproduce with new actors.

## Isolated checks

- [Ten tests](tests.log), including a 32-request acceptance race, capacity reduction, stale GPS, surge radius, privacy, stream cleanup and rate limiting.
- [ASGI benchmark](benchmark.log) with network latency excluded.
- Additional wall-clock check using test_api.API helpers. Wait 30.3 seconds after the first offer, try the old ID (409), poll the second rider and accept the replacement (200). The order ID stayed constant and the offer ID changed. The automated timeout test advances stored deadlines for faster repetition.

The surge and rate-limit thresholds were checked locally. This report makes no claim about long-term uptime, performance under unrelated traffic, or data survival after a free-instance restart.

