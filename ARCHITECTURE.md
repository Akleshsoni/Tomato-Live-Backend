<h1 align="center">Tomato Live<br>Backend Architecture</h1>

<p align="center">
  India AI Open 2026 · Software Engineer (Backend)<br>
  Aklesh Soni · December 2026
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&amp;logoColor=white" alt="Python 3.12">
  <img src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&amp;logoColor=white" alt="FastAPI">
  <img src="https://img.shields.io/badge/SQLite-003B57?logo=sqlite&amp;logoColor=white" alt="SQLite">
  <img src="https://img.shields.io/badge/Docker-2496ED?logo=docker&amp;logoColor=white" alt="Docker">
</p>

<p align="center">
  <strong><a href="README.md">Project overview</a> ·
  <a href="https://tomato-live-backend.onrender.com/docs">Swagger UI</a> ·
  <a href="README.md#live-order-check">Live test results</a></strong>
</p>

<p align="center">
  <a href="#system-design">Design</a> ·
  <a href="#data-model">Data model</a> ·
  <a href="#dispatch-safety">Dispatch safety</a> ·
  <a href="#route-batching">Batching</a> ·
  <a href="#rider-locations">Locations</a> ·
  <a href="#live-tracking">Tracking</a> ·
  <a href="#trade-offs">Trade-offs</a>
</p>

## System design

The restaurant's request ends after one transaction saves both the `READY` status and a dispatch job. A background worker reads that job, finds eligible riders and offers the order to one rider at a time. The API can return before a rider is available.

```mermaid
flowchart TD
    A["Order API"] --> B[("SQLite orders and payments")]
    P["Signed webhook"] --> B
    A -->|"READY transaction"| Q[("Dispatch jobs")]
    Q --> W["Async worker"]
    R["Rider pings"] --> G[("Latest locations and R-tree")]
    G --> W
    W --> O["Time-limited offer"]
    O -->|"Rider accepts"| C["Check and assign"]
    C --> B
    B --> T["Tracking snapshot"]
    G --> T
    D[("Local road graph")] --> T
    T --> S["Customer SSE stream"]
    T --> H["Support answers"]
```

| Module | Responsibility |
| --- | --- |
| [main.py](main.py) | Starts the worker, validates JWTs and input, enforces order transitions, verifies webhooks and serves SSE. |
| [store.py](store.py) | Defines the schema, transaction boundaries, nearest-rider search, job loop and acceptance checks. |
| [support.py](support.py) | Builds tracking snapshots, estimates arrival and classifies support questions and delay signals. |
| [roads.py](roads.py) | Computes road-based leg times locally and marks approximate legs. |
| [monitoring.py](monitoring.py) | Tracks HTTP timings and worker health without keeping request data. |
| [recovery.py](recovery.py) | Optionally saves and restores encrypted SQLite snapshots through PostgreSQL. |

## Data model

```mermaid
erDiagram
    ACTORS ||--o| GEO : locates
    ACTORS ||--o{ ORDERS : places
    ACTORS ||--o{ ORDERS : prepares
    ACTORS o|--o{ ORDERS : delivers
    ORDERS ||--o| PAYMENTS : records
    ORDERS ||--o| JOBS : queues
    ORDERS ||--o| DISPATCH_FAULTS : tracks
    ORDERS ||--o{ OFFERS : generates
    ACTORS ||--o{ OFFERS : receives
    ORDERS ||--o{ HISTORY : records
    ORDERS ||--o| STOPS : occupies
```

The three links between actors and orders represent different roles. Each order has one customer, one restaurant and at most one assigned rider.

| Table | Key or constraint | Purpose |
| --- | --- | --- |
| `actors` | Integer `seq`, unique public `id` | Stores role, rider capacity, position and server timestamps. |
| `geo` | R-tree keyed by `seq` | Stores the latest rider position as a bounding point. |
| `orders` | Unique `(customer_id, idem)` | Keeps the normalized request, total, payment flag, status and optional rider. |
| `payments` | Unique event ID and unique order ID | Prevents duplicate events and multiple successful payments for the same order. |
| `jobs` | Primary key `order_id`, indexed `due` | Schedules the next dispatch attempt or offer timeout. |
| `dispatch_faults` | One row per failing order | Retains consecutive failures, error type, time and paused state across restarts. |
| `offers` | Partial unique index on `order_id` | Preserves offer history while allowing only one open or accepted offer per order. |
| `stops` | Primary key `order_id`, unique route and position | Stores ordered stops. Customers never receive another customer's coordinates. |
| `history` | Sequence number, indexed by order | Records state, offer, payment and batch milestones inside their write transactions. |
| `demo_actors` | Actor ID mapped to a run | Separates the demo rider pool from evaluation actors and other demos. |

### Order lifecycle

```mermaid
stateDiagram-v2
    [*] --> PLACED
    PLACED --> ACCEPTED : Paid and restaurant accepts
    ACCEPTED --> READY : Restaurant finishes preparation
    READY --> PICKED_UP : Assigned rider collects
    PICKED_UP --> DELIVERED : Assigned rider delivers
    PLACED --> CANCELLED
    ACCEPTED --> CANCELLED
    READY --> CANCELLED
    CANCELLED --> [*]
    DELIVERED --> [*]
```

A verified payment sets `paid=true`. The restaurant still needs to accept the order. A rider accepting an offer sets `rider_id` while the order stays `READY` until pickup.

- A customer can cancel their own `PLACED` order. The restaurant or an admin can cancel before pickup. Cancellation removes the job and closes outstanding offers in the same transaction.
- Repeating an order request with the same customer, idempotency key and normalized payload returns the existing order. A changed payload under the same key returns HTTP 409.
- The payment handler verifies HMAC-SHA256 over the timestamp and raw body, checks a five-minute timestamp window and matches the amount to the order. It records the event and updates the payment flag together.

## Dispatch safety

### What prevents double assignment?

SQLite's `BEGIN IMMEDIATE` serializes writers. The code performs no network waits inside the transaction. Three checks protect different parts of the assignment.

| Decision | Guard |
| --- | --- |
| Offer a slot | Count assigned orders in `READY` or `PICKED_UP` plus unexpired open offers. The sum must be below capacity. |
| Accept an offer | Match the rider ID, check the offer deadline, verify a recent ping and count active assignments again. |
| Commit assignment | Set the rider only if the order is still unassigned and `READY`. Mark the offer accepted and remove its job before committing. |

For example, a rider with capacity two, one active delivery and one pending offer has no free slots. Accepting that offer converts one reservation into one assignment. Delivery or cancellation releases capacity.

The final assignment uses this conditional update in [accept()](store.py). If no row changes, the transaction rolls back and the API returns HTTP 409.

```sql
UPDATE orders
SET rider_id = ?, updated = ?
WHERE id = ? AND status = 'READY' AND rider_id IS NULL
```

SQLite also runs `guard_assignment` when an update changes the rider to a non-null ID. It rejects direct replacements, unpaid or non-ready orders, non-rider identities and writes that would exceed the active capacity. Releasing an assignment during a confirmed kitchen handoff remains possible. The application transaction still validates the offer, expiry and recent GPS. The trigger supplements those checks and the partial unique index.

### What happens at the 30-second deadline?

```mermaid
sequenceDiagram
    participant W as Worker
    participant A as Rider A
    participant API as Order API
    participant B as Rider B
    W->>A: Offer visible through polling
    Note over A,API: Deadline passes
    A->>API: Accept expired offer
    API-->>A: 409 Conflict
    W->>W: Expire offer and search again
    W->>B: Next offer visible through polling
    B->>API: Accept in time
    API-->>B: 200 with assigned order
```

The API compares server time to `expires` inside the transaction. Even if the worker is late, acceptance at or after the deadline fails. For 30 seconds after expiry the search skips that rider for this order. If nobody qualifies, the worker schedules a retry one second later.

A reservation also has a GPS freshness boundary. The worker stores `min(offer expiry, last ping + 60 seconds)` as its next wake-up time. For example, a rider whose last ping was 59 seconds ago is checked again in one second. If another ping arrived in time, the worker recalculates the wake-up without moving the offer expiry. Otherwise it expires the reservation and selects the next eligible rider in the same transaction.

A returning rider can ping before an overdue worker runs. The location transaction caps outstanding offer expiries at the previous freshness boundary before updating the timestamp. This prevents a late ping from reviving an old offer. The HTTP handler never picks a replacement. Accepted orders follow the separate custody rules below.

The worker reads up to eight due jobs per pass. If a backlog remains, it yields for 3 ms. An idle worker sleeps until the next deadline, an event or a one-second fallback. The event is cleared before reading the queue. A concurrent notification arriving after this read wakes the next wait. Only the committed row determines which job is eligible.

READY, confirmed reassignment and operator retries signal the worker after commit. When capacity opens or a rider comes back online, the worker can advance up to 32 waiting searches from the next second. It excludes open offers and jobs in error backoff. The limit bounds extra work for a rider who might be far from the waiting orders. Jobs survive process restarts when the database file survives. If an assigned rider stops sending pings, the order stays assigned and tracking becomes unavailable.

### Recovering a delivery

GPS silence removes a rider from candidate searches after 60 seconds. It cannot establish who holds the food. An admin can inspect `GET /api/ops/incidents`. For a stale pickup the owning restaurant confirms that the order remains in its custody. For a stale delivery the action is to contact the rider.

```mermaid
flowchart TD
    A["GPS silent for 60 seconds"] --> B{"Order already picked up?"}
    B -->|Yes| C["Keep rider and flag for contact"]
    B -->|No| D{"Kitchen confirms custody?"}
    D -->|No| E["Keep assignment and hide stale ETA"]
    D -->|Yes| F{"Still READY with same stale rider?"}
    F -->|No| G["Reject stale request"]
    F -->|Yes| H["Revoke offer and enqueue atomically"]
    H --> I["Worker searches for another rider"]
```

Under `BEGIN IMMEDIATE`, `confirm_redispatch` checks ownership, expected rider, freshness and order state. It revokes the accepted offer, removes both old route positions, clears the rider, enqueues a job and records `REDISPATCHED`. A paired order keeps its own assignment. The revoked rider can no longer read the order, collect it or receive another offer for that order. Updating subscribers happens after commit.

The same write lock guards pickup. If pickup commits first the restaurant sees 409. If redispatch commits first the old pickup sees 409 while unassigned or 403 once another rider accepts. In a two-rider switch the audit history contains two assignments separated by an explicit revocation. Only one can be active.

### Failed jobs

A transaction rolls back if reservation creation fails. The worker records a separate retry for the affected order, with delays of 1, 2 and 4 seconds. A fourth consecutive failure removes the due job and marks its fault row as parked. The admin view reports the exception class without exposing its message. A successful retry clears prior failures. An empty nearby rider pool is an ordinary one-second retry. Database-wide operational errors go to the worker retry loop.

A parked job raises an alert and customer support reports a pause. An admin can resolve the cause and submit a replay. Deleting the parked row and recreating the job in one transaction allows only one concurrent replay to succeed. Cancellation clears both queue and fault state. The integration test injects an SQLite trigger into a disposable database, verifies that an unrelated order proceeds, restarts the worker and races five replay requests.

## Route batching

When a rider accepts a second order, [the planner](routes.py) considers two active, unbatched `READY` orders from one restaurant. It sorts destinations by distance from the restaurant. With two drops and no return leg, the shorter first leg minimizes total travel because the distance between the drops is the same either way.

For a kitchen K and stops A then B, calculate the additional distance to B as `distance(K,A) + distance(A,B) - distance(K,B)`. Only group the deliveries when that extra distance is at most the greater of 250 metres and 25% of the direct route to B. Incompatible orders retain independent assignments.

The route ID and positions are saved during acceptance. The assigned rider can inspect the plan. A customer sees only the number of preceding stops and their own ETA. Before the first stop closes, the second estimate includes both legs and 30 seconds for handoff. Delivery or cancellation immediately refreshes the remaining estimate. Stop sequence is advisory and the state machine still authorizes each delivery independently.

## Rider locations

Each five-second ping refreshes the rider's timestamp. The first fix and subsequent moves update one R-tree entry. An unchanged position skips the spatial write and still refreshes availability. A hundred riders at that cadence average 20 pings per second. Storage for locations grows with the number of riders, independent of the number of pings.

1. Use the R-tree to find riders in a bounding box around the restaurant.
2. Exclude riders silent for 60 seconds, those without capacity and recently expired candidates for the same order.
3. Calculate the Haversine distance to the remaining points and choose the nearest within 5 km. The search expands to 10 km if at least 10 ready orders at this restaurant await assignment (`SURGE`), or the order has waited 15 seconds (`WAITING`). The timeline records the selected policy on each offer.

Pings less than 100 ms apart for the same rider receive HTTP 429. The broader search can help when nearby capacity is exhausted, but it also increases the number of distance calculations.

## Live tracking

With `?resume=true`, the server pairs each snapshot with the latest committed sequence for that order. Both reads happen without yielding on the single event loop. Each event ID combines the order ID and sequence. Authorization runs before cursor validation. A reconnect with `Last-Event-ID` reads events after the cursor through the snapshot sequence, including payment and assignment changes that can leave the order status unchanged.

The newest 32 milestones go into the frame in chronological order. A longer gap sets `truncated` and the client can rebuild its list from the timeline. Location updates carry the latest coordinates without appending GPS history. The browser retries a dropped connection three times, keeping credentials in memory. The restart test disconnects at placement and reconnects after delivery against the same database. Data lost with an ephemeral disk cannot be reconstructed from an event ID.

The order owner, an admin or the demo's scoped observer can subscribe to `GET /api/orders/{id}/track`. The stream sends an initial snapshot. After a committed change, the producer pushes a new snapshot into each subscriber's queue. A slow client retains the latest 16 snapshots. At capacity, a new event displaces the oldest queued snapshot.

The stream checks for stale GPS even if pings stop. Idle streams send a keepalive comment at least every 15 seconds. A default reconnect returns current state. The durable timeline is available separately. Terminal status, token expiry or disconnection releases the subscription.

### One delivery on Render

These four snapshots came from a single connection on 21 December 2026. The rider started at the restaurant, then moved halfway toward the destination after pickup.

| Snapshot | Status | ETA | What changed |
| ---: | --- | ---: | --- |
| 1 | `READY` | 261 s | The estimate includes a 60-second handoff. |
| 2 | `PICKED_UP` | 201 s | Only the trip to the customer remains. |
| 3 | `PICKED_UP` | 101 s | A new rider ping shortens the remaining distance. |
| 4 | `DELIVERED` | `null` | The final event clears location and ETA. |

### How ETA is calculated

The preceding example is outside road coverage. In central Nagpur the service loads a [derived OpenStreetMap database](roads/README.md) into memory. Routing data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), ODbL 1.0. A grid limits the nearest-node search to nine cells. A* minimizes travel time on directed edges. The heuristic divides straight-line distance by the highest modeled speed of 32 km/h. That lower bound never overestimates the remaining modeled time. The cache holds up to 4,096 node pairs and 2,048 recent snaps.

Each leg includes access to both snapped nodes. A missing route, two different points snapping to one node, or a point outside coverage triggers a straight-line estimate at 20 km/h. The response names the method. Both identical coordinates produce zero travel time. Pickup adds 60 seconds until the order is collected. A preceding stop adds its journey and 30 seconds. The final sum is rounded up to a whole second. An unassigned order or stale GPS yields a null location and ETA.

Rider selection and the batch detour check still use geographic distance. The road graph is used for customer arrival estimates. This keeps graph search outside the dispatch transaction. The server uses static speeds and cannot observe traffic jams or turn restrictions.

### Support and delay classification

After access checks, the service splits a question at punctuation or conjunctions in English, Hindi and Hinglish. A local multinomial Naive Bayes classifier scores recognized words per clause with add-one smoothing. The eight topics are status, delay, ETA, payment, timeline, dispatch, batch and cancellation. Explicit cancellation words take priority within a clause. Repeated topics share one tool result per request. Devanagari or recognized Hinglish phrases select Hindi replies. Unknown words alone trigger a list of supported topics. This small model can misclassify mixed or ambiguous questions.

Each reply calls `get_order_tracking` and `classify_delay`. Delay and dispatch questions use `get_dispatch_summary` to count offers, expirations and confirmed replacements without identifying earlier riders. Payment and timeline questions also call `get_payment_state` or `get_latest_event`. Only these read-only functions supply facts. The API reports their names. `get_customer_options` checks whether a customer can cancel a PLACED order. `get_delay_evidence` calculates elapsed seconds from recorded order and rider timestamps. The `evidence` object contains the results for the additional tools used. No GPS age is reported after delivery. No prompt can invoke a write operation or supply a different order through the question. The tracking tool shares its snapshot with SSE. In the hosted check, the support answer reported the same 101-second ETA as snapshot 3.

The admin view at `GET /api/ops/delays` returns up to 500 open orders. Signals include pending payment, restaurant acceptance, rider availability and stale GPS. Preparation over 15 minutes, pickup over 10 minutes after assignment and delivery over 30 minutes trigger duration flags. The service has no traffic or incident feed, so it cannot infer the underlying cause.

## Evaluation and operations

The console creates two fixed orders, a restaurant, a customer and one rider per run. An in-process HTTP client signs fresh synthetic payments and calls the same endpoints as an external client. No user-supplied payment or order ID can be signed through the demo. Its observer can read only its own synthetic customer's data for five minutes. A later run removes old demo data after one hour of rider inactivity. The server caps concurrent demo drivers at 12.

The separate race demo gives a single synthetic rider a 90-second token with access to its own offers, acceptance and an audit scoped to the signed order. Fixed test inputs exercise the payment and idempotency guards before dispatch. The browser issues 20 independent HTTP requests. A final read counts committed assignments, accepted offers and payments. HTTP concurrency depends on the client and proxy. SQLite still serializes the writes. Unclaimed synthetic jobs are cancelled on the first due pass after they reach two minutes of age.

Token buckets use monotonic time and retain at most 20,000 keys per process. Rejections include `Retry-After`. Restarting resets the buckets. This complements the role and ownership checks.

| Operation | Key | Burst | Refill |
| --- | --- | ---: | ---: |
| GPS ping | Rider | 1 | 10/s |
| Create order | Customer | 500 | 30/s |
| Ask support | Viewer | 20 | 2/s |
| Seed test actors | Client IP | 40 | 1/s |
| Start demo | Client IP | 5 | 1 per 15 s |
| Start race | Client IP | 3 | 1 per 20 s |
| Test offer polling and acceptance | Synthetic rider | 50 | 2/s |

The health endpoint reads the job table and requires a successful worker pass within ten seconds. The admin metrics endpoint reports counts across the database, including demo traffic, and process-local worker and stream statistics. The benchmark always uses its own empty file.

### Operational signals

The service returns an `X-Request-ID` response header. The middleware times response headers, so a long SSE connection contributes its startup time. It keeps the last 512 API samples excluding the public status probe and 128 per route template. Slow requests and server errors log the route template and request ID. A five-second worker or job lag raises an alert. With at least 20 samples, p95 over one second or a 5xx share above 5% also raises an alert. These counters reset after restart. The admin first-offer p95 is derived from up to 500 recent first offers and their READY events. It excludes orders still waiting, so check the queue lag alongside it.

### Recovery boundaries

SQLite is authoritative while the single worker runs. With remote recovery enabled, the first scheduled checkpoint runs after three seconds. A background thread backs up changes at 30-second intervals thereafter and on graceful shutdown. It compresses the snapshot, encrypts the bytes with Fernet and writes one revisioned row in a dedicated PostgreSQL database. Remote connections require certificate verification. A conditional update rejects a stale revision. A lost response after commit can require a restart to reload the revision.

The first scheduled save after startup, the next save after an error and operator-requested saves read back the committed payload, compare revision and bytes and validate a disposable database. A single async lock serializes the timer and admin command. Only the operator can request this check. Verification records a timestamp distinct from the last successful upload. An ordinary scheduled upload can be newer than the last verified revision. Public status distinguishes the latest saved revision from a verified one without disclosing connection details. A failed attempt raises an alert and schedules a retry even on an idle database. The cumulative failure count stays in admin metrics after a successful retry clears the alert.

The optional [storage check](check_storage.py) reuses the same connection and table preparation logic inside a rollback-only PostgreSQL transaction. It uses EXPLAIN without ANALYZE to plan insert and update statements. It never installs a snapshot. The service still needs a real successful write to confirm recovery is operating.

On startup the service checks the checkpoint before initializing tables. It accepts both the original encrypted SQLite image and the newer compressed format. Decompression is bounded by the snapshot limit. A missing local file is restored by decrypting, validating SQLite integrity, foreign keys and the orders table, then atomically renaming a temporary file. A surviving file takes precedence. Startup fails if configured storage is unreachable or the key is wrong. Keep the original file and storage paired, stop the first instance before moving and never run concurrent writers. This is a recovery aid for small demos. The single row offers no historical rollback, the size limit is 16 MiB and a crash can lose all updates since the last successful save. The admin view reports failures and checkpoint time. Regular tested backups and a persistent primary remain necessary for production.

## Trade-offs

| Choice | Limitation | Next step |
| --- | --- | --- |
| Single SQLite writer and local job table | Long queries block the event loop. Ephemeral hosting can erase orders and jobs. | Use persistent storage now. For multiple replicas, move to PostgreSQL/PostGIS with row locks and a transactional outbox. |
| In-process SSE queues | Slow subscribers may miss intermediate snapshots. Separate replicas would not share events. | Use shared event delivery with replay cursors for multiple instances. |
| Restaurant confirmation before reassignment | A kitchen must actively confirm custody. A silent rider after pickup requires human follow-up. | Add verified handoff records and incident escalation. |
| Offline road graph | The extract has limited coverage and assumed speeds. | Extend coverage and measure error against observed journeys. |
| Evaluation-only pricing and accounts | Clients supply mock prices. The actor endpoint can create test identities. | Disable evaluation hooks outside testing and add catalog pricing, managed identity, refunds and monitoring. |

At 50,000 daily orders the average arrival rate is about 0.58 orders per second. Peak-hour latency, long-running connections and recovery under load need separate measurements. See [local benchmark results](README.md#benchmark-results) and [integration tests](test_api.py) for the current evidence.
