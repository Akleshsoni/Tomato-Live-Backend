<h1 align="center">Tomato Live<br>Order Dispatch and Live Tracking</h1>

<p align="center">
  India AI Open 2026 · Round 2<br>
  <strong>Software Engineer (Backend) · Build</strong>
</p>

<p align="center">Aklesh Soni · December 2026</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&amp;logoColor=white" alt="Python 3.12">
  <img src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&amp;logoColor=white" alt="FastAPI">
  <img src="https://img.shields.io/badge/SQLite-003B57?logo=sqlite&amp;logoColor=white" alt="SQLite">
  <img src="https://img.shields.io/badge/Docker-2496ED?logo=docker&amp;logoColor=white" alt="Docker">
  <img src="https://img.shields.io/badge/Swagger-497A16?logo=swagger&amp;logoColor=white" alt="Swagger">
</p>

<p align="center">
  <strong><a href="https://tomato-live-backend.onrender.com">Live API</a> ·
  <a href="https://tomato-live-backend.onrender.com/docs">Swagger UI</a> ·
  <a href="https://tomato-live-backend.onrender.com/health">Health check</a> ·
  <a href="ARCHITECTURE.md">Architecture</a></strong>
</p>

<p align="center">
  <a href="#project-overview">Overview</a> ·
  <a href="#dispatch-pipeline">Dispatch</a> ·
  <a href="#benchmark-results">Results</a> ·
  <a href="#run-the-project">Run locally</a> ·
  <a href="#api-walkthrough">API walkthrough</a> ·
  <a href="#verification">Tests</a> ·
  <a href="#ai-usage-log">AI usage</a>
</p>

## Project overview

When a restaurant marks an order ready, Tomato Live finds the nearest rider with room for another delivery. The rider has 30 seconds to accept. Once assigned, the customer can follow the rider's location and estimated arrival through a live event stream.

The API and dispatch worker run in one FastAPI process. PostgreSQL with PostGIS or local SQLite stores orders, payment events, offers and queued jobs. A GiST or R-tree index narrows the rider search before the worker calculates distances.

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
| M4 · Dispatch | Outstanding offers reserve capacity. Acceptance rechecks expiry, availability and order ownership under a write lock. |
| M5 · Tracking | Server-sent events (SSE) deliver updated status, coordinates and ETA. Stale coordinates and ETA return as `null`. |
| M6 · Payments | HMAC-SHA256 verification over the raw request body, timestamp checks, amount validation and replay protection. |
| M7 · Support | An offline Naive Bayes classifier identifies tracking and delay questions. Two tools read order facts and classify delay signals. |
| G1 and G2 · Testing | HTTP integration tests and a simulator with 100 moving riders and 200 orders by default. |
| Bonus | Search radius expands from 5 km to 10 km at 20 due jobs. Rider location updates are limited to 10 per second. |

## Benchmark results

Two isolated local runs with PostgreSQL 17, PostGIS 3.5, one API process, 100 moving riders, capacity two and simulated two-second trips.

| Arrival pattern | Delivered | Total time including drain | HTTP responses | Client p95 | Peak per rider | Duplicate accepts observed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 300 over 120 seconds | 300/300 | 122.71 s | 9,001 | 400.43 ms | 2 | 0 |
| 500 submitted together | 500/500 | 24.45 s | 4,601 | 2,429.99 ms | 2 | 0 |

The client limits ordinary HTTP requests to 16 in flight. The p95 includes waiting for that slot and excludes the separate SSE sample. An earlier unbounded task run with a 40-connection pool failed with an HTTP read error. The bounded runs do not establish the cause or prove capacity at 500 concurrent connections. Both final runs completed before a teardown warning when the test database shut down ahead of the worker. These are simulator measurements on loopback. Live hosting and organizer tests are unverified.

### PostgreSQL deployment

Use a dedicated empty database on persistent storage. Enable PostGIS once with `CREATE EXTENSION IF NOT EXISTS postgis;` as a database administrator. Give the application user schema creation rights in that database. Set `DATABASE_URL` in the service secret settings to the provider connection string with its required TLS settings. Keep one worker and the existing JWT and webhook secrets. A blank URL uses SQLite. Switching databases does not import old rows. Back up existing data before changing deployments. Drain active orders and migrate any required history separately. Check health, create a test order, restart the service and confirm the same order survives before directing traffic to it.

### Reproduce the dashboard

Run the local setup below with evaluation enabled, using a fresh database for each workload. In another terminal with the same webhook secret, run one command. In a third terminal run the viewer and visit http://127.0.0.1:8765.

```bash
python simulate.py --orders 300 --window 120 --report run.json
# Alternative on a fresh database
python simulate.py --orders 500 --report run.json
# Viewer
python dashboard.py run.json
```

The viewer reads only the selected local snapshot. Pending counts ready orders awaiting acceptance, including outstanding offers. Pause freezes the view while the workload continues. Rider pings are synthetic. ETA comes from a sampled customer tracking stream. Never run the simulator against production data.

For the PostGIS integration suite set `TEST_DATABASE_URL` to a disposable PostGIS database with permission to create schemas. Run `python -m unittest -v test_api`. Without this variable the tests use temporary SQLite databases. CI runs both suites. Each test uses its own schema or file.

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

Open [local Swagger UI](http://localhost:8000/docs) or inspect the [OpenAPI schema](http://localhost:8000/openapi.json). The root path redirects to Swagger UI.

### Configuration

For repeatable local runs, copy [.env.example](.env.example) to `.env` and set the values below instead of generating new secrets each session. Keep `.env` out of Git.

| Variable | Purpose |
| --- | --- |
| `JWT_SECRET` | Random signing key of at least 32 characters. Keep it stable across restarts. |
| `WEBHOOK_SECRET` | Shared signing key for the mock provider. Use the competition's specified test value only on the evaluation deployment. |
| `ENABLE_EVAL` | Set to `true` to enable the test actor endpoint. Keep disabled outside evaluation and local testing. |
| `DB_PATH` | Defaults to `tomato.db` locally. The container uses `/data/tomato.db`. |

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

### 4. Track the delivery and ask for help

The customer, restaurant, assigned rider or admin can read `GET /api/orders/{id}`. For a live stream, set `TOKEN` to the customer's or admin's token and `ORDER_ID` to the created ID. Start the stream before delivery.

```bash
curl -N -H "Authorization: Bearer $TOKEN" "http://localhost:8000/api/orders/$ORDER_ID/track"
```

Each SSE data line contains a JSON snapshot. Reconnect for the latest state. Browser clients can use streaming fetch with an Authorization header.

The owner or admin can call `POST /api/support/ask` with either “Where is my order?” or “Why is it late?”.

```json
{
  "order_id": "REPLACE_WITH_ORDER_ID",
  "question": "Why is it late?"
}
```

Admins can review the 500 oldest open orders and their delay signals at `GET /api/ops/delays`. API errors follow the format `{"error":{"code":409,"message":"..."}}`.

## Verification

Run [the integration suite](test_api.py) against temporary databases and isolated HTTP servers.

```bash
python -m unittest -v
```

The tests cover concurrent order creation, forged and replayed webhooks, access control, late acceptance, competing requests for one offer, live ETA changes and stale rider data.

For a simulation, run a fresh local server and set the same `WEBHOOK_SECRET` in a second terminal. The simulator reads the shell environment directly. Choose one command per run.

```bash
# Default workload
python simulate.py

# Larger workload
python simulate.py --orders 300
```

Use an isolated instance you control. Start with an empty database for each run or allow 60 seconds for old riders to go offline.

## Deployment

For Docker, set `DB_PATH=/data/tomato.db` in your local `.env` file.

```bash
docker build -t tomato .
docker run --env-file .env -p 8000:8000 -v tomato-data:/data tomato
```

The [Render deployment](https://tomato-live-backend.onrender.com) served the health check and Swagger UI on 21 December 2026. Full order processing on the hosted service remains unverified.

> [!IMPORTANT]
> The free Render instance can sleep and its local SQLite data can disappear on restart or redeployment. For continuous evaluation through 31 January 2027, use one always-on replica with external PostgreSQL/PostGIS or a persistent volume mounted at `/data`, writable by UID 10001. Keep HTTPS and streaming enabled, disable proxy buffering and use the host-provided `PORT`.

## Project documentation

| File | What to look for |
| --- | --- |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Data model, concurrency guarantees and scaling trade-offs |
| [main.py](main.py) | API routes, JWT roles, payments and streaming |
| [store.py](store.py) | SQLite and PostGIS schemas, spatial queries, job queue and offer acceptance |
| [support.py](support.py) | ETA calculation, intent classification and delay signals |
| [Dockerfile](Dockerfile) | Single-process container configuration |

## Current limitations and future scope

- ETA uses straight-line distance and a fixed speed. Road routing and traffic data would improve arrival estimates.
- Dispatch supports multiple active orders per rider. Route optimization for paired deliveries remains future work.
- SQLite serializes writes. A multi-instance deployment would need coordinated locking and shared event delivery.
- Support answers two order-related intents. The classifier uses recorded signals and cannot establish an unobserved cause such as traffic.
- The evaluation API accepts mock prices. A commercial deployment would need server-side pricing and refund handling.

## AI usage log

| Date | Tool | Contribution |
| --- | --- | --- |
| 21 Dec 2026 | OpenAI Codex | Generated the initial implementation, tests, simulator, Docker configuration and documentation from the competition brief. Ran local integration tests and a simulated workload. |
| 21 Dec 2026 | OpenAI Codex | Checked the deployed health endpoint and Swagger UI, then reorganized this README and documented the remaining verification steps. |

AI-assisted revision on 21 Dec 2026 added the PostGIS option, recovery checks, simulator metrics, local viewer and CI configuration. Six contract tests passed locally on each database.
