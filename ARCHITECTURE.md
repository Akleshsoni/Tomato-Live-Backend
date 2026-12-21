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
    T --> S["Customer SSE stream"]
    T --> H["Support answers"]
```

| Module | Responsibility |
| --- | --- |
| [main.py](main.py) | Starts the worker, validates JWTs and input, enforces order transitions, verifies webhooks and serves SSE. |
| [store.py](store.py) | Defines the schema, transaction boundaries, nearest-rider search, job loop and acceptance checks. |
| [support.py](support.py) | Builds tracking snapshots, estimates arrival and classifies support questions and delay signals. |

## Data model

```mermaid
erDiagram
    ACTORS ||--o| GEO : locates
    ACTORS ||--o{ ORDERS : places
    ACTORS ||--o{ ORDERS : prepares
    ACTORS o|--o{ ORDERS : delivers
    ORDERS ||--o| PAYMENTS : records
    ORDERS ||--o| JOBS : queues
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

The worker handles up to eight due jobs per pass and sleeps for 50 ms between passes. Jobs survive process restarts when the database file survives. If an assigned rider stops sending pings, the order stays assigned and tracking becomes unavailable.

## Route batching

When a rider accepts a second order, [the planner](routes.py) considers two active, unbatched `READY` orders from one restaurant. It sorts destinations by distance from the restaurant. With two drops and no return leg, the shorter first leg minimizes total travel because the distance between the drops is the same either way.

For a kitchen K and stops A then B, calculate the additional distance to B as `distance(K,A) + distance(A,B) - distance(K,B)`. Only group the deliveries when that extra distance is at most the greater of 250 metres and 25% of the direct route to B. Incompatible orders retain independent assignments.

The route ID and positions are saved during acceptance. The assigned rider can inspect the plan. A customer sees only the number of preceding stops and their own ETA. Before the first stop closes, the second estimate includes both legs and 30 seconds for handoff. Delivery or cancellation immediately refreshes the remaining estimate. Stop sequence is advisory and the state machine still authorizes each delivery independently.

## Rider locations

Each five-second ping replaces the rider's current coordinates and updates one R-tree entry. A hundred riders at that cadence average 20 pings per second. Storage for locations grows with the number of riders, independent of the number of pings.

1. Use the R-tree to find riders in a bounding box around the restaurant.
2. Exclude riders silent for 60 seconds, those without capacity and recently expired candidates for the same order.
3. Calculate the Haversine distance to the remaining points and choose the nearest within 5 km. The search expands to 10 km if at least 10 ready orders at this restaurant await assignment (`SURGE`), or the order has waited 15 seconds (`WAITING`). The timeline records the selected policy on each offer.

Pings less than 100 ms apart for the same rider receive HTTP 429. The broader search can help when nearby capacity is exhausted, but it also increases the number of distance calculations.

## Live tracking

The order owner, an admin or the demo's scoped observer can subscribe to `GET /api/orders/{id}/track`. The stream sends an initial snapshot. After a committed change, the producer pushes a new snapshot into each subscriber's queue. A slow client retains the latest 16 snapshots. At capacity, a new event displaces the oldest queued snapshot.

The stream checks for stale GPS even if pings stop. Idle streams send a keepalive comment at least every 15 seconds. Reconnecting returns current state. The durable timeline is available separately. Terminal status, token expiry or disconnection releases the subscription.

### One delivery on Render

These four snapshots came from a single connection on 21 December 2026. The rider started at the restaurant, then moved halfway toward the destination after pickup.

| Snapshot | Status | ETA | What changed |
| ---: | --- | ---: | --- |
| 1 | `READY` | 261 s | The estimate includes a 60-second handoff. |
| 2 | `PICKED_UP` | 201 s | Only the trip to the customer remains. |
| 3 | `PICKED_UP` | 101 s | A new rider ping shortens the remaining distance. |
| 4 | `DELIVERED` | `null` | The final event clears location and ETA. |

The model assumes 20 km/h, or 180 seconds per kilometre. Before pickup, it adds rider-to-restaurant and restaurant-to-customer distances plus the handoff. After pickup it uses the direct rider-to-customer distance. Missing assignment or a stale ping yields a null location and ETA.

### Support and delay classification

After checking ownership, a local Naive Bayes classifier selects status or delay wording. Both intents call `get_order_tracking` and `classify_delay`. The answer uses the same snapshot as the SSE endpoint. In the hosted check, the support answer reported the same 101-second ETA as snapshot 3.

The admin view at `GET /api/ops/delays` returns up to 500 open orders. Signals include pending payment, restaurant acceptance, rider availability and stale GPS. Preparation over 15 minutes, pickup over 10 minutes after assignment and delivery over 30 minutes trigger duration flags. The service has no traffic or incident feed, so it cannot infer the underlying cause.

## Evaluation and operations

The console creates two fixed orders, a restaurant, a customer and one rider per run. An in-process HTTP client signs fresh synthetic payments and calls the same endpoints as an external client. No user-supplied payment or order ID can be signed through the demo. Its observer can read only its own synthetic customer's data for five minutes. A later run removes old demo data after one hour of rider inactivity. The server caps concurrent demo drivers at 12.

Token buckets use monotonic time and retain at most 20,000 keys per process. Rejections include `Retry-After`. Restarting resets the buckets. This complements the role and ownership checks.

| Operation | Key | Burst | Refill |
| --- | --- | ---: | ---: |
| GPS ping | Rider | 1 | 10/s |
| Create order | Customer | 500 | 30/s |
| Ask support | Viewer | 20 | 2/s |
| Seed test actors | Client IP | 40 | 1/s |
| Start demo | Client IP | 5 | 1 per 15 s |

The health endpoint reads the job table and requires a successful worker pass within ten seconds. The admin metrics endpoint reports counts across the database, including demo traffic, and process-local worker and stream statistics. The benchmark always uses its own empty file.

## Trade-offs

| Choice | Limitation | Next step |
| --- | --- | --- |
| Single SQLite writer and local job table | Long queries block the event loop. Ephemeral hosting can erase orders and jobs. | Use persistent storage now. For multiple replicas, move to PostgreSQL/PostGIS with row locks and a transactional outbox. |
| In-process SSE queues | Slow subscribers may miss intermediate snapshots. Separate replicas would not share events. | Use shared event delivery with replay cursors for multiple instances. |
| Assignment retained after signal loss | A silent rider can leave an order stranded. | Add an operator recovery flow that verifies custody before reassignment. |
| Straight-line ETA | Roads, traffic and multi-stop routes are absent. | Incorporate routing data and measure prediction error. |
| Evaluation-only pricing and accounts | Clients supply mock prices. The actor endpoint can create test identities. | Disable evaluation hooks outside testing and add catalog pricing, managed identity, refunds and monitoring. |

At 50,000 daily orders the average arrival rate is about 0.58 orders per second. Peak-hour latency, long-running connections and recovery under load need separate measurements. See [local benchmark results](README.md#benchmark-results) and [integration tests](test_api.py) for the current evidence.
