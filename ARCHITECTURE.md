# Dispatch and tracking

```mermaid
flowchart TD
  A[Customer and restaurant] --> B[FastAPI order state machine]
  P[Signed payment event] --> B
  B --> D[(PostGIS or SQLite WAL)]
  B --> Q[Durable jobs table]
  Q --> W[Async worker]
  R[Rider pings] --> G[GiST or R-tree and latest point]
  G --> W
  W --> O[Reserved offers]
  O --> C[Transactional acceptance]
  C --> D
  D --> T[Tracking snapshot]
  G --> T
  T --> S[SSE and support tools]
```

## Data model

| Table | Key and purpose |
|---|---|
| actors | Integer seq for spatial joins, unique external id, role, capacity, current coordinates and server ping times |
| geo | SQLite-only R-tree keyed by seq, one bounding point per rider |
| orders | id, customer, restaurant, optional rider, total, payload, timestamps, status and payment flag. Unique customer and idempotency key |
| payments | Unique provider event id and unique order id |
| jobs | Order id and indexed due time, persisted across restarts |
| offers | Offer id, order id, rider id, expiry and state. One open or accepted offer per order |

## Walkthrough

**Why can't two riders take an order?** READY and its job commit together. Only worker() drains jobs. SQLite uses BEGIN IMMEDIATE. PostgreSQL serializes application writers with transaction-scoped advisory lock 79823511. All writers must follow this convention. Each offer reserves a slot. The worker counts unexpired reservations plus active assignments and applies a partial unique index to offers. Acceptance checks ownership, expiry, recent ping and active count again inside the transaction. A conditional update requires READY with no rider. Closing the job and assigning the rider commit together. Delivery or cancellation drops the order out of the active count. No network awaits occur inside transactions.

**What happens at 30 seconds?** The accept path rejects at or after expires even when the worker hasn't run. The due job expires the offer and skips that rider for another 30 seconds, trying the next closest candidate. If nobody qualifies it retries every second. A rider going silent after assignment loses live tracking but keeps the order. Manual recovery for a stranded order after pickup remains future work.

**How do location writes scale?** Each ping updates one point and one actor, with no history growth per ping. An indexed bounding box narrows candidates before exact Haversine distance. Only riders seen in the last 60 seconds qualify. Normally search within 5 km. At 20 due jobs the radius increases to 10 km. Pings less than 100 ms apart return 429. At 100 riders and five-second intervals the average is 20 pings per second. Dense areas still require scanning candidates.

**Where does ETA come from?** Before pickup, add rider-to-shop and shop-to-customer distances, allowing 60 seconds for handoff. After pickup use the direct remaining leg. Assume 20 km/h, no traffic model. Unknown or stale locations produce null ETA. SSE polls every 500 ms and coalesces changes, so very short intermediate states can be missed. Terminal snapshots close the connection.

**How does support stay grounded?** After ownership verification the classifier picks status or delay wording. Both intents call get_order_tracking and classify_delay. Only returned fields supply facts. Preparation over 15 minutes, pickup over 10 minutes and delivery over 30 minutes produce threshold signals. These signals cannot establish a root cause such as traffic.

## Limits and next steps

SQLite keeps the queue and orders atomic on one machine. Synchronous queries can stall the event loop. One database writer and polling per stream limit horizontal scale. At higher throughput replace the global PostgreSQL lock with order and rider row locks, an outbox and shared event fanout. Add server-priced catalog, refunds, provider-managed authentication, abuse controls for evaluation endpoints and monitoring before handling real money. 50,000 daily orders average 0.58 per second, but peak traffic and long-duration reliability require separate testing.

## Recovery and deployment boundaries

Startup reconciles READY orders without riders against the jobs table before the worker starts. Existing timers win. Missing timers use the open offer deadline or the current time. The restart test kills the API process, removes a timer from the test database, and checks the original offer and paid state after startup. Persistent database storage is required.

PostGIS uses geography in longitude/latitude order, a partial GiST index for riders, ST_DWithin in metres and spherical nearest-neighbour ordering with a sequence tie breaker. SQLite uses bounding boxes and Haversine. Boundary distances can differ slightly. Synchronous database calls make network latency significant. Keep the application near the database and restart the process if its single connection is lost.
