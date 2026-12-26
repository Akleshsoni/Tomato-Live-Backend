<h1 align="center">Tomato Live<br>Order Dispatch and Live Tracking</h1>

<p align="center">
  India AI Open 2026 · Round 2<br>
  <strong>Software Engineer (Backend) · Build</strong>
</p>

<p align="center">Aklesh Soni · December 2026</p>

<p align="center">
  <a href="https://github.com/Akleshsoni/Tomato-Live-Backend/actions/workflows/verify.yml"><img src="https://github.com/Akleshsoni/Tomato-Live-Backend/actions/workflows/verify.yml/badge.svg" alt="Verify backend"></a>
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&amp;logoColor=white" alt="Python 3.12">
  <img src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&amp;logoColor=white" alt="FastAPI">
  <img src="https://img.shields.io/badge/SQLite-003B57?logo=sqlite&amp;logoColor=white" alt="SQLite">
  <img src="https://img.shields.io/badge/Docker-2496ED?logo=docker&amp;logoColor=white" alt="Docker">
  <img src="https://img.shields.io/badge/Swagger-497A16?logo=swagger&amp;logoColor=white" alt="Swagger">
</p>

<p align="center">
  <strong><a href="https://tomato-live-backend.onrender.com">Open live demo</a> ·
  <a href="https://tomato-live-backend.onrender.com/docs">Swagger UI</a> ·
  <a href="https://tomato-live-backend.onrender.com/health">Health check</a> ·
  <a href="https://tomato-live-backend.onrender.com/api/status">Live metrics</a> ·
  <a href="ARCHITECTURE.md">Architecture</a></strong>
</p>

<p align="center">
  <a href="#project-overview">Overview</a> ·
  <a href="#dispatch-pipeline">Dispatch</a> ·
  <a href="#live-order-check">Live check</a> ·
  <a href="#benchmark-results">Results</a> ·
  <a href="#run-the-project">Run locally</a> ·
  <a href="#api-walkthrough">API walkthrough</a> ·
  <a href="#verification">Tests</a> ·
  <a href="#ai-usage-log">AI usage</a>
</p>

[![Tomato Live console showing a two-order route and actual API events during a local demo](docs/dispatch.jpg)](https://tomato-live-backend.onrender.com/)

## Project overview

When a restaurant marks an order ready, Tomato Live finds the nearest rider with room for another delivery. An online rider has 30 seconds to accept. Once assigned, the customer can follow the rider's location and estimated arrival through a live event stream.

The API and dispatch worker run in one FastAPI process. SQLite stores orders, payment events, offers and queued jobs. An R-tree index narrows the rider search before the worker calculates distances.

### Check the assignment race in one click

Open [Tomato Live](https://tomato-live-backend.onrender.com/) and select **Run race test**. The browser sends 20 concurrent accept requests for the **same rider and offer**. Compare the HTTP responses with a fresh database read. Use **Save JSON** to keep the request IDs, timings, response checks and committed counts. The download excludes the token.

| Check | Expected result |
| --- | --- |
| Retry checkout with the same idempotency key | Same order ID |
| Accept before payment / invalid signature / payment replay | HTTP 409 / 401 / 409 |
| Accept one offer 20 times | One HTTP 200 and nineteen HTTP 409 responses |
| Check committed state | One assignment, one accepted offer, one payment, no queued job |

[View an example result](docs/race.jpg). This exercises duplicate requests. The [integration suite](test_api.py) separately tests contention across orders, expiry, pickup versus reassignment and direct writes that would exceed capacity.

### Try the dispatch console

Open [the console](https://tomato-live-backend.onrender.com/) and select **Run live demo**. Two synthetic orders from the same kitchen go through signed payments, the queue and real offer acceptance. Switch between Order A and Order B and ask where the second order is. The second ETA accounts for the first stop until delivery.

Try “मेरा ऑर्डर कब आएगा?”, “payment hua hai?” or “Last update?” in Order support. Open **Service health** for a chart of the last 24 first-offer times, queued jobs, retries, paused jobs and the latest remote backup state. The chart uses service-wide observations.

The illustrated map uses accelerated GPS pings to finish in about 20 seconds. A demo has its own rider pool and a short-lived, read-only viewer token. It requires `ENABLE_EVAL=true`. No login or personal location is needed.

Routing data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright). The [offline graph and extraction notes](roads/README.md) cover central Nagpur. The demo uses estimated road speeds. Outside coverage the API labels the fallback explicitly.

### Recover from a missing rider

Before acceptance, the worker checks the earlier of the 30-second offer deadline and 60 seconds since the last ping. An offline rider's reservation expires immediately at that boundary. A fresh ping keeps the original offer deadline. A rider who returns after going offline must wait for a new offer.

After acceptance, losing GPS for 60 seconds hides the rider position and ETA. The restaurant can request another rider only after confirming that the food is still at the kitchen. A pickup that wins the race blocks the switch. A successful switch invalidates the former rider's access. [See the transaction and failure cases](ARCHITECTURE.md#recovering-a-delivery).

## Dispatch pipeline

```mermaid
flowchart TD
    A["Customer places order"] --> B["Verify signed payment"]
    B --> C["Restaurant accepts and marks ready"]
    C --> D["Queue dispatch job"]
    D --> E{"Eligible rider nearby?"}
    E -->|No| F["Retry after one second"]
    F --> E
    E -->|Yes| G["Reserve capacity and offer order"]
    G -->|Expired| D
    G -->|Accepted| H["Assign rider in a transaction"]
    H --> I["Stream location, ETA and delivery status"]
```

| Requirement | Implementation |
| --- | --- |
| M1 · Access | JWT roles for customers, restaurants, riders and admins. Request validation and consistent JSON errors. |
| M2 · Orders | Customer-scoped idempotency keys, legal status transitions and cancellation rules. |
| M3 · Locations | Five-second rider pings. Riders become ineligible after 60 seconds of silence. |
| M4 · Dispatch | Outstanding offers reserve capacity. Acceptance rechecks expiry, rider availability and the current assignment under a write lock. |
| M5 · Tracking | Server-sent events (SSE) deliver updated status, coordinates and ETA. Stale coordinates and ETA return as `null`. |
| M6 · Payments | HMAC-SHA256 verification over the raw request body, timestamp checks, amount validation and replay protection. |
| M7 · Support | A local classifier covers eight topics. Seven read-only tools answer compound questions, return evidence and classify delays. Hindi, English and common Hinglish phrases are supported. |
| G1 and G2 · Testing | HTTP integration tests and a simulator with 100 moving riders and 200 orders by default. |
| Bonus · Route batching | Two compatible orders share a pickup and ordered drop-offs. The planner checks the detour and adjusts the second ETA. |
| Bonus · Surge | Search expands from 5 to 10 km when the restaurant has at least 10 ready orders awaiting assignment or an order waits 15 seconds. |
| Bonus · Rate limits | Bounded token buckets on location, order creation, support and evaluation endpoints. HTTP 429 includes a retry delay for bucket exhaustion. |

## Live order check

On 21 December 2026, one test order went from `PLACED` to `DELIVERED` on [Render](https://tomato-live-backend.onrender.com/docs). The test used two riders, two customer accounts, one restaurant and a signed mock payment.

| Check | Observed response |
| --- | --- |
| Order retry and access | A retry returned the same order ID. The second customer received HTTP 403. |
| Payment | The restaurant could not accept the unpaid order. The webhook rejected a bad signature (401), accepted the signed event (200) and rejected a replay (409). |
| Dispatch | Only the closer rider received the offer. The first acceptance succeeded and repeating it returned 409. |
| Live tracking | One SSE connection reported `READY`, `PICKED_UP`, a location update and `DELIVERED`. The remaining ETA fell from 201 to 101 seconds after the rider moved. |
| Support | The delay answer identified the missing payment. After pickup, the tracking answer matched the stream's 101-second ETA. |

On the v1.2 deployment, the two-order demo reached `DELIVERED` on both streams. The second order reported a preceding stop, then removed it after the first delivery. Hindi ETA, Hinglish payment and English timeline replies included their tool names. The central Nagpur route reported `eta_source=road`.

[See the event-by-event walkthrough](ARCHITECTURE.md#live-tracking) · [Try the API](#api-walkthrough)

## Benchmark results

| Local burst · 22 December 2026 | Result |
| --- | ---: |
| Orders delivered / riders | 300 / 100 |
| Elapsed time | 10.02 s |
| Duplicate assignments / capacity violations | 0 / 0 |
| Peak active orders per rider | 2 |
| Two-stop routes recorded | 67 |
| Ready to first offer · median / p95 | 0.001 s / 3.113 s |
| Ready to acceptance · p95 | 4.345 s |

[Raw results](docs/benchmark.json) · [Reproduce the test](benchmark.py)

This local run used one restaurant, one customer, co-located destinations and two-second simulated trips. The client sent the entire order burst before accepting offers. With 200 available slots, some of the 300 orders had to wait for capacity. The audit replayed committed assignments and deliveries, checked foreign keys and confirmed an empty queue. Results vary by machine. The organizer's simulator and sustained daily traffic have yet to be evaluated.

A [second burst on 26 December](docs/burst-v1.6.json) completed 300 orders in 15.18 seconds while the integration suite ran on the same host. Peak load was two orders per rider, with zero duplicate assignments and zero capacity violations. The first-offer p95 was 4.52 seconds. The two runs used different software versions and machine loads.

### Paced traffic with one tracking subscription per order

The [v1.6 paced run on 26 December 2026](docs/paced.json) used five restaurants, 300 distinct customers, randomized addresses in central Nagpur and 100 riders sending synthetic pings every five seconds. It submitted 30 waves of 10 orders, spaced 3.8 seconds apart. Each accepted delivery was held for four seconds. Earlier orders were already in transit while new orders were being placed.

| Local measurement | Result |
| --- | ---: |
| Deliveries completed / customer streams verified | 300 / 300 |
| Total time including pacing | 115.71 s |
| Ready to first offer · p95 | 0.005 s |
| Ready to acceptance · p95 | 1.088 s |
| Duplicate assignments / capacity violations | 0 / 0 |

In earlier runs, p95 from READY to first offer was [2 ms on v1.5](docs/paced-v1.5.json) and [51 ms on v1.4](docs/previous-paced.json). Since v1.5, a commit signals the worker immediately. These are single measurements on a shared test host. The v1.6 run overlapped with integration tests. In the burst above, full capacity still dominates tail latency.

[The test driver](paced.py) checks the order and rider on every stream, a non-null ETA before pickup, a pickup event and a terminal delivery with no ETA. The 300 streams are spread over the run. This measures local HTTP behavior under a specific workload. Public network latency, cold starts and the competition's workload can change the results.

### Stress test with 500 moving riders

The [v1.5 stress run](docs/stress.json) completed 1,000 synthetic orders for 1,000 customers across five restaurants in **97.72 seconds** on a local server. The driver sent 20 waves of 50 orders spaced 4.8 seconds apart. It checked a separate SSE stream for each delivery and audited the committed database at the end.

| Local measurement | Result |
| --- | ---: |
| Completed orders / verified streams | 1,000 / 1,000 |
| Duplicate assignments / capacity violations | 0 / 0 |
| Peak active deliveries per rider | 2 |
| Two-stop routes | 148 |
| READY to first offer, median / p95 | 3 ms / 7 ms |
| READY to rider acceptance, p95 | 2.887 s |

The first attempt exhausted the simulator's HTTP connection pool. The revised driver gives long-lived tracking streams a separate pool and limits concurrent short requests. Polling hundreds of riders contributes to acceptance time. An earlier paced run lost a connection during a five-second ping. The short-request pool now retires idle connections after two seconds to avoid reusing a socket near the server timeout. These tests do not measure traffic on the shared public host.

## Run the project

Install Python 3.12 with SQLite R-tree support. Clone the repository and open its directory.

```bash
git clone https://github.com/Akleshsoni/Tomato-Live-Backend.git
cd Tomato-Live-Backend
```

<details open>
<summary><strong>Windows · PowerShell</strong></summary>

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
$env:JWT_SECRET = python -c "import secrets; print(secrets.token_hex(32))"
$env:WEBHOOK_SECRET = python -c "import secrets; print(secrets.token_hex(32))"
$env:ENABLE_EVAL = "true"
python -m uvicorn main:app --workers 1
```

</details>

<details>
<summary><strong>Linux and macOS · Bash</strong></summary>

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
export JWT_SECRET=$(python -c 'import secrets; print(secrets.token_hex(32))')
export WEBHOOK_SECRET=$(python -c 'import secrets; print(secrets.token_hex(32))')
export ENABLE_EVAL=true
uvicorn main:app --workers 1
```

</details>

Open [local Swagger UI](http://localhost:8000/docs) or inspect the [OpenAPI schema](http://localhost:8000/openapi.json). The [local console](http://localhost:8000/) runs on the same service.

### Configuration

For repeatable local runs, copy [.env.example](.env.example) to `.env` and set the values below instead of generating new secrets each session. Keep `.env` out of Git.

| Variable | Purpose |
| --- | --- |
| `JWT_SECRET` | Random signing key of at least 32 characters. Keep it stable across restarts. |
| `WEBHOOK_SECRET` | Shared signing key for the mock provider. Use the competition's specified test value only on the evaluation deployment. |
| `ENABLE_EVAL` | Set to `true` to enable the test actor endpoint. Keep disabled outside evaluation and local testing. |
| `DB_PATH` | Defaults to `tomato.db` locally. The container uses `/data/tomato.db`. |
| `RECOVERY_DATABASE_URL` | Optional dedicated PostgreSQL URL. Leaving it empty turns off remote snapshots. |
| `RECOVERY_KEY` | Required with remote snapshots. Use a separate random secret of at least 32 characters. |

## API walkthrough

### 1. Create test accounts

In Swagger UI, expand `POST /api/eval/actors`, choose **Try it out**, paste the body below and select **Execute**.

```json
{
  "riders": 2,
  "restaurants": 1,
  "customers": 1,
  "near": { "lat": 21.14, "lng": 79.08 },
  "rider_capacity": 2
}
```

The response contains IDs and 24-hour bearer tokens. Choose **Authorize** and paste just the token for the role you are testing. Switch tokens as the order changes hands. Riders start online at the supplied coordinates. Continue sending pings during manual testing.

<details>
<summary>Local administrator token</summary>

Run this in the same environment as the server with the same JWT signing key.

```bash
python -c "from main import token; print(token('ops','admin'))"
```

</details>

### 2. Place and pay for an order

As the customer, call `POST /api/orders` with a fresh UUID in the `Idempotency-Key` header. Replace the restaurant ID with the value from step 1.

```json
{
  "restaurant_id": "REPLACE_WITH_RESTAURANT_ID",
  "total": 250,
  "delivery_location": { "lat": 21.15, "lng": 79.10 }
}
```

Amounts are integers in minor units. You can supply `"items": [{"name":"tea","quantity":2,"price":125}]` instead of `total`. The destination defaults to the customer's seed point. Repeating the same payload and key returns the original order. Changing the payload with that key returns HTTP 409.

The mock provider calls `POST /api/payments/webhook` with a signed event.

```json
{
  "id": "evt-1",
  "type": "payment.succeeded",
  "data": { "order_id": "REPLACE_WITH_ORDER_ID", "amount": 250 }
}
```

Set `X-Signature` to `t=UNIX_SECONDS,v1=HEX`. Compute HEX as the HMAC-SHA256 digest of the timestamp, a literal dot and the exact body bytes. See `signed()` in [simulate.py](simulate.py) for a working client. Timestamps must fall within five minutes. Duplicate payments return HTTP 409. Payment sets `paid=true` and leaves the restaurant in control of acceptance.

### 3. Dispatch and deliver

| Actor | Request | Action |
| --- | --- | --- |
| Restaurant | `POST /api/orders/{id}/status` | Send `{"status":"ACCEPTED"}`, then `{"status":"READY"}`. |
| Rider | `POST /api/riders/{id}/location` | Send `{"lat":21.14,"lng":79.08}` every five seconds. |
| Rider | `GET /api/riders/{id}/offers` | Read the current `offer_id` and `order_id`. |
| Rider | `POST /api/riders/{id}/offers/{offerId}/accept` | Accept within 30 seconds. Leave the body empty. |
| Assigned rider | `POST /api/orders/{id}/status` | Send `PICKED_UP`, then `DELIVERED` using the same status body format. |

The customer can cancel while the order is `PLACED`. The restaurant or an admin can send `CANCELLED` until pickup. The mock provider does not process refunds.

To test a safe replacement, stop the assigned rider's pings before pickup. Keep a second nearby rider online. After at least 60 seconds, use the owning restaurant's bearer token to call `POST /api/orders/{id}/redispatch` with the current rider ID and an explicit confirmation.

```json
{"rider_id":"REPLACE_WITH_ASSIGNED_RIDER_ID","food_at_restaurant":true}
```

On success the order is still `READY`, with `rider_id: null`. The worker searches again. The previous rider is excluded from this order. A fresh ping, a different assignment, an unconfirmed handoff or an order already picked up results in 409. A different restaurant receives 403.

### 4. Track the delivery and ask for help

The customer, restaurant, assigned rider or admin can read `GET /api/orders/{id}`. For a live stream, set `TOKEN` to the customer's or admin's token and `ORDER_ID` to the created ID. Start the stream before delivery.

```bash
curl -N -H "Authorization: Bearer $TOKEN" "http://localhost:8000/api/orders/$ORDER_ID/track"
```

Each SSE data line contains a JSON snapshot. Browser clients can use streaming fetch with an Authorization header. The default stream remains compatible with consumers that expect a data line first.

For recovery, append `?resume=true` to the tracking URL. Save the SSE `id` after processing each complete frame. On reconnect send that ID, including the order prefix, in the `Last-Event-ID` header.

```bash
curl -N -H "Authorization: Bearer $TOKEN" -H "Last-Event-ID: $LAST_ID" \
  "http://localhost:8000/api/orders/$ORDER_ID/track"
```

The response includes a fresh snapshot and up to 32 missed `milestones` in commit order. If `truncated` is true, fetch the full `/timeline` for that order. GPS changes can share the same ID. Always render the newest coordinates. An invalid or foreign-order ID returns 422. An unknown position returns 409, so reconnect without the cursor. Recovery requires the original database and a valid viewer token.

The stream reports `eta_seconds`, `distance_m` and `eta_source`. The source is `road`, `straight_line`, `mixed` for journeys using both methods, `stationary`, or `unavailable` when there is no current location. After delivery the stream sends a terminal event and closes.

Call `POST /api/support/ask` with the order owner's token. Admins and scoped demo viewers can also use it. Try “Where is my order?”, “Why is it late?”, “कितना समय लगेगा?”, “Payment hua hai?”, “Is there another stop?”, “Last update?” or “राइडर क्यों बदला?”. The API returns the recorded status, intent, reply language, tool names, ETA and delay signal. A question without a recognized keyword returns `unknown` with the stored status and supported topics.

```json
{
  "order_id": "REPLACE_WITH_ORDER_ID",
  "question": "Why is it late?"
}
```

Try “Did I pay and can I cancel?” or “मेरा पेमेंट हुआ और ऑर्डर कब आएगा?” The response keeps `intent` for the first topic, lists unique topics in `intents` and supplies `evidence` keyed by extra tool name. A delay reply can include time since the last GPS ping and the count of expired offers. Cancellation advice checks the customer's current eligibility. Asking never changes the order.

Admins can review the 500 oldest open orders and their delay signals at `GET /api/ops/delays`. API errors follow the format `{"error":{"code":409,"message":"..."}}`.

### 5. Inspect a decision

| Request | Access | Result |
| --- | --- | --- |
| `GET /api/riders/{id}/route` | Matching rider | Active pickup groups, ordered delivery stops and batch status |
| `GET /api/orders/{id}/timeline` | Owner, admin or scoped demo viewer | Committed milestones in sequence, with Unix timestamps and dispatch policy |
| `GET /api/status` | Public | First-offer times, API p95, worker heartbeat, queue counters, alerts and checkpoint verification state |
| `GET /api/ops/incidents` | Admin | Up to 100 failed dispatches and 100 active deliveries without fresh GPS. No contact details or coordinates. |
| `POST /api/ops/dispatch/{id}/retry` | Admin | After correcting an error, replay a paused dispatch once. An empty body is sufficient. |
| `POST /api/ops/checkpoint` | Admin | Save an encrypted remote copy and verify it in a disposable directory. Limited to one request per 30 seconds. |
| `GET /api/ops/metrics` | Admin | Queue, offers, orders, streams, surge and batch counts plus per-route p95, first-offer timing and recovery diagnostics |
| `POST /api/demo/race` | Evaluation mode | Creates an isolated synthetic order and a 90-second token for its offer test |
| `GET /api/demo/race/result` | Test token | Reads committed counters for the order in the token |
| `POST /api/demo/start` | Evaluation mode | Starts a fixed scenario and returns two synthetic order IDs and an observer token that expires after five minutes |

## Verification

Run [the integration suite](test_api.py) against temporary databases and isolated HTTP servers.

```bash
python -m unittest -v
```

The suite includes concurrent order and payment requests, a race between 20 accept calls, capacity reservations, offline exclusion, late acceptance, cancellation, route eligibility, authorization, rate limits, demo isolation, SSE transitions, a restart with a pending offer, missed events across a restart, invalid tracking cursors, the SQL assignment guard, scoped demo permissions, multilingual support, metrics and road routing against a reference Dijkstra search.

One of these tests, `test_loss_of_local_disk`, needs `TEST_PG` set to a disposable, empty loopback PostgreSQL database. It restarts the app on a fresh path, checks the original order, pending offer and token, and exercises wrong-key and stale-write handling. The test leaves its checkpoint table in that test database. Never use a production database for this check.

All **50 tests** passed locally with a temporary PostgreSQL server. The [statement coverage report](docs/coverage.txt) measured **94.3%** across the tracked Python modules, including Uvicorn subprocesses. See [.coveragerc](.coveragerc) for exclusions. Coverage measures executed statements and cannot prove every scheduling interleaving is correct.

```bash
# Optional coverage run on Linux with TEST_PG pointing to a fresh disposable database
python -m pip install "coverage>=7.10,<8"
python -m coverage erase
TEST_COVERAGE=1 python -m coverage run -m unittest -v
python -m coverage combine
python -m coverage report --fail-under=90
```

[GitHub Actions](.github/workflows/verify.yml) runs the suite, audits the 300-order simulation and smoke-tests the Docker image on changes to main and pull requests. A Compose check replaces the container and reads the same order using its original token.

Choose a workload below to start a temporary local server, send orders, then verify the committed history and database integrity. The first two use 300 orders. The stress run uses 1,000. It uses temporary credentials and removes its own test database on exit.

```bash
python benchmark.py
python benchmark.py --paced
python benchmark.py --stress
```

For a simulation, run a fresh local server and set the same `WEBHOOK_SECRET` in a second terminal. The simulator reads the shell environment directly. Choose one command per run.

```bash
# Default workload
python simulate.py

# Larger workload
python simulate.py --orders 300
```

Use an isolated instance you control. Start with an empty database for each run or allow 60 seconds for old riders to go offline.

### Bounded live check

On an evaluation service you operate with `ENABLE_EVAL=true`, run `python verify_live.py https://YOUR-SERVICE`. The check reads Swagger and verifies the ten required method/path pairs. It races 20 accept requests for one test offer, reads the committed result, then creates four independent two-order demos. It verifies eight SSE streams, changing coordinates, road ETAs, one assignment per order and a complete timeline. It also checks English and Hindi support answers against a delivered order and reports the backup state separately. The reported offer and assignment timings use server-recorded milestones. Time to the first frame also includes the network and demo setup. The script prints aggregate measurements without bearer tokens or identifiers.

## Deployment

### Local persistence at no additional service cost

Fill the secrets in a private `.env` as above. Run `docker compose up --build -d --wait` and open [the local API](http://localhost:8000/docs). Compose uses a Docker-managed `orders` volume at `/data`. Replacing the container retains the file. `docker compose down` stops the service and keeps the volume. Deleting the volume or losing this machine removes the only local copy. This setup binds to localhost.

### Single Docker container

For Docker, set `DB_PATH=/data/tomato.db` in your local `.env` file.

```bash
docker build -t tomato .
docker run --env-file .env -p 8000:8000 -v tomato-data:/data tomato
```

Use [health](https://tomato-live-backend.onrender.com/health) to check the database and dispatch worker and [Swagger UI](https://tomato-live-backend.onrender.com/docs) for the API contract. See [live checks](#live-order-check) and [how to repeat them](#bounded-live-check). Local restart tests retain the database file. Continuous uptime, hosted persistence and the full competition load remain unverified.

> [!IMPORTANT]
> The free Render instance can sleep and its local SQLite data can disappear on restart or redeployment. For continuous evaluation through 31 January 2027, use one always-on replica with a persistent volume mounted at `/data`, writable by UID 10001. Keep HTTPS and streaming enabled, disable proxy buffering and use the host-provided `PORT`.

### Recovery on a single instance

A writable persistent volume is the simplest way to retain SQLite. For a small demo with ephemeral storage, an optional recovery path saves encrypted snapshots to a separate PostgreSQL database. This option is disabled by default. Check [live status](https://tomato-live-backend.onrender.com/api/status). `checkpoint_enabled` reports configuration. `checkpoint_state` reports the latest known local outcome.

| State | Meaning |
| --- | --- |
| `disabled` | The running process has no remote database URL. |
| `pending` | Storage is configured and the first save is due. |
| `verified` | This process validated the current revision after reading it back or restoring it. |
| `saved` | A newer upload committed without a separate read-back check. |
| `error` | The last attempt failed. The next scheduled attempt retries with verification. |

1. Use an isolated PostgreSQL database per environment and a role that owns the checkpoint table. The app enables row-level security on this table. Keep it outside any publicly exposed API. Configure its URL as `RECOVERY_DATABASE_URL` in the host's secret settings. Use a trusted TLS certificate for remote connections.
2. Generate a separate key once with `python -c "import secrets; print(secrets.token_hex(32))"`. Keep `RECOVERY_KEY` and `JWT_SECRET` stable and outside the repository. Retain them securely for recovery.
3. Optional before deployment, run `python check_storage.py` in the checkout with the two recovery variables set privately in the environment or a local, ignored `.env`. The command checks the schema and plans writes in a transaction it rolls back. It validates an existing encrypted snapshot in a temporary directory. No live SQLite file is opened. A pass does not establish network access from the hosting provider.
4. Start one instance. Create a test order, wait for a successful checkpoint and check `diagnostics.checkpoint_time` through the admin metrics endpoint. Rehearse restore with a disposable instance and the original instance stopped. See [failure cases](ARCHITECTURE.md#recovery-boundaries).

For a manual check call `POST /api/ops/checkpoint` with an admin bearer token. On success it returns `verified`, `revision`, `sqlite_bytes` and `stored_bytes`. The service reads the encrypted bytes back, checks the revision, decrypts a temporary copy and runs database consistency checks. The live file stays in place. Disabled storage returns 409. Verification failure returns 503. Check `diagnostics.last_verified_at` for the latest successful verification.

The restore test runs locally. Check the hosted service separately after any change to its settings. Periodic snapshots cannot guarantee zero data loss or keep the service awake.

## Project documentation

| File | What to look for |
| --- | --- |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Data model, concurrency guarantees and scaling trade-offs |
| [main.py](main.py) | API routes, JWT roles, payments and streaming |
| [store.py](store.py) | SQLite schema, spatial queries, job queue and offer acceptance |
| [support.py](support.py) | ETA calculation, intent classification and delay signals |
| [roads.py](roads.py) | Offline A* travel time, snapping, fallback and multi-stop estimates |
| [monitoring.py](monitoring.py) | Request identifiers, latency windows and worker alerts |
| [recovery.py](recovery.py) | Optional encrypted checkpoint and startup restore |
| [routes.py](routes.py) | Two-stop planning and distance calculations |
| [tracking.py](tracking.py) | Bounded SSE subscriber queues, keepalives and stale-location handling |
| [demo.py](demo.py) | Isolated scenario using the same HTTP handlers as the API |
| [limits.py](limits.py) | Token buckets and retry headers |
| [schemas.py](schemas.py) | OpenAPI response contracts |
| [Dockerfile](Dockerfile) | Single-process container configuration |

## Current limitations and future scope

- Road estimates cover central Nagpur and use static speeds. The next step is to measure errors against real journeys and add traffic data.
- The planner pairs at most two ready orders with the same pickup. Their stop order is advisory. Cross-restaurant optimization remains future work.
- SQLite serializes writes. A multi-instance deployment would need coordinated locking and shared event delivery.
- Support uses a small curated vocabulary. Mixed questions work best with punctuation or explicit conjunctions such as “and”, “aur” or “और”. The classifier uses recorded signals and cannot establish an unobserved cause such as traffic.
- The evaluation API accepts mock prices. A commercial deployment would need server-side pricing and refund handling.

## AI usage log

| Date | Tool | Contribution |
| --- | --- | --- |
| 21 Dec 2026 | OpenAI Codex | Generated the initial implementation, tests, simulator, Docker configuration and documentation from the competition brief. Ran local integration tests and a simulated workload. |
| 21 Dec 2026 | OpenAI Codex | Checked the deployed health endpoint and Swagger UI, then reorganized this README and documented the remaining verification steps. |
| 21 Dec 2026 | OpenAI Codex | Ran a live test order with mock payment and SSE tracking, reran the local integration suite and updated both documentation files. |
| 21 Dec 2026 | OpenAI Codex | Added two-stop planning, restaurant-level surge rules, rate limits, event-driven tracking, a live test console, operational views and response schemas. Expanded the tests and ran browser checks and the database-backed benchmark. |
| 21 Dec 2026 | OpenAI Codex | Added offline road-time estimates, six support intents, the service health panel, adaptive queue polling, an optional recovery path and CI checks. Ran HTTP, route, browser, recovery and local burst tests. |
| 21 Dec 2026 | OpenAI Codex | Rechecked the public order lifecycle and two-stop tracking, added the paced workload, recorded local measurements and adjusted the Docker readiness check to tolerate startup connection resets. |
| 21 Dec 2026 | OpenAI Codex | Implemented restaurant-confirmed reassignment, isolated dispatch retries, an admin incident list, order-specific dispatch explanations, operational charts, coverage checks and the 1,000-order simulator. Tested race conditions, stale GPS, fault recovery and desktop and mobile layouts. |
| 21 Dec 2026 | OpenAI Codex | Added the live offer race, database assignment guard, resumable tracking and seven integration tests. Checked the desktop and mobile demo, ran the test suite with a disposable PostgreSQL instance and audited local dispatch workloads. |
| 21–22 Dec 2026 | OpenAI Codex | Implemented after-commit worker notifications, stationary GPS updates, compound support questions, checkpoint verification, local Compose persistence and an eight-stream live check. Added regression tests and compared local workload measurements. |
| 26 Dec 2026 | OpenAI Codex | Added a GPS freshness check for open offers, backup verification states and a storage check that rolls back its changes. Extended the live checker to cover the API contract, concurrent acceptance and support. Tested rider timeouts, recovery, desktop and mobile layouts. |

The web interface bundles [DM Sans under the SIL Open Font License](web/OFL.txt).
