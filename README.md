# Tomato-Live-Backend

Real-time food delivery backend featuring automated nearest-rider dispatch, live order tracking, dynamic ETA, secure payment webhooks, JWT authentication, concurrency-safe assignments, and AI-powered customer support. Built with FastAPI for India AI Open 2026.

A single-city delivery API with a durable dispatch queue, signed mock payments and live SSE tracking. Python 3.12, FastAPI and SQLite with R-tree. One process, one persistent local disk.

## Run locally

Use a new directory with Python 3.12 and SQLite R-tree enabled. In Bash:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
export JWT_SECRET=$(python -c 'import secrets; print(secrets.token_hex(32))')
export WEBHOOK_SECRET=$(python -c 'import secrets; print(secrets.token_hex(32))')
export ENABLE_EVAL=true
uvicorn main:app --workers 1
```

PowerShell alternative after creating the virtual environment:

```powershell
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
$env:JWT_SECRET = python -c "import secrets; print(secrets.token_hex(32))"
$env:WEBHOOK_SECRET = python -c "import secrets; print(secrets.token_hex(32))"
$env:ENABLE_EVAL = "true"
python -m uvicorn main:app --workers 1
```

Alternatively copy .env.example to .env and fill it with your own values. Keep the JWT key stable across restarts. Open http://localhost:8000/docs for interactive OpenAPI. Raw schema at /openapi.json. Root redirects to docs. Health check at /health.

## Test logins and contract

1. POST /api/eval/actors with `{"riders":2,"restaurants":1,"customers":1,"near":{"lat":21.14,"lng":79.08},"rider_capacity":2}`. Enabled only with ENABLE_EVAL=true. Each group returns IDs and 24-hour bearer tokens. Riders start online at near. No static passwords. In Swagger Authorize paste only the token, switching actors at each step. Server operator can mint an admin locally in the same environment with `python -c "from main import token; print(token('ops','admin'))"`.
2. Customer POST /api/orders with header Idempotency-Key (new UUID per order) and `{"restaurant_id":"REPLACE","total":250,"delivery_location":{"lat":21.15,"lng":79.10}}`. Integer amounts in minor units. Instead of total, supply items such as `[{"name":"tea","quantity":2,"price":125}]`. Mock prices are client supplied. Destination defaults to the customer's seed point. Exact retry returns the same order, changed payload returns 409.
3. POST /api/payments/webhook with `{"id":"evt-1","type":"payment.succeeded","data":{"order_id":"REPLACE","amount":250}}`. X-Signature is t=UNIX_SECONDS,v1=HEX where HEX is HMAC-SHA256 over timestamp + "." + unchanged request bytes. See signed() in simulate.py. Five-minute tolerance, duplicate event or second payment returns 409. Payment marks paid=true. The restaurant explicitly accepts next.
4. Restaurant POST /api/orders/{id}/status with `{"status":"ACCEPTED"}`, then READY. Customer can cancel PLACED. Restaurant or admin can cancel before pickup via CANCELLED. No refunds in this mock.
5. Rider POST /api/riders/{id}/location every five seconds with lat/lng. Poll GET /api/riders/{id}/offers then POST /api/riders/{id}/offers/{offerId}/accept with no body. Assigned rider sends PICKED_UP then DELIVERED on the status endpoint.
6. GET /api/orders/{id} as owner, restaurant, assigned rider or admin. Owner/admin can stream the latest state with the following command. Each data line is JSON. Reconnect for a fresh snapshot. Browser clients should use streaming fetch with an Authorization header.
   
   ```bash
   curl -N -H "Authorization: Bearer $TOKEN" "http://localhost:8000/api/orders/$ORDER_ID/track"
   ```
7. Owner/admin POST /api/support/ask with `{"order_id":"REPLACE","question":"Why is it late?"}`. Also try "Where is my order?". Admin GET /api/ops/delays returns up to 500 oldest open orders with operational signals. Errors use `{"error":{"code":409,"message":"..."}}`.

## Verify

Run `python -m unittest -v` for independent HTTP tests on ephemeral ports with temporary databases. For load testing, start a fresh server using the commands above. In a second shell set WEBHOOK_SECRET to the same local value as the server. If using .env, export it into the simulator environment too.

```bash
python simulate.py
python simulate.py --orders 300
```

Use a separate empty DB_PATH for each run or wait 60 seconds for previous riders to go offline. The simulator uses 100 moving riders, signs payments and completes deliveries with a simulated two-second trip. Run only on an isolated instance you control. A local 300-order run finished in 11.11 seconds with max observed active load 2 and no duplicate assignments. This measures a synthetic workload with one restaurant and customer. Public network performance and the organizer's simulator remain unverified.

## Deployment checklist

Build with `docker build -t tomato .` and run with `docker run --env-file .env -p 8000:8000 -v tomato-data:/data tomato`. Set DB_PATH=/data/tomato.db for containers. Use an always-on Docker host with one replica, writable persistent disk at /data for UID 10001, public HTTPS, PORT configured by the host, streaming enabled and proxy buffering off. Set JWT_SECRET privately, ENABLE_EVAL=true and WEBHOOK_SECRET to the exact test value from the competition brief. Never use evaluation settings for real customers. Test /health, /docs and a full flow from outside the host. Keep it running through January 31, 2027. Docker and public hosting have not been tested here.

## Feature status and AI usage

M1–M6 implemented locally. M7 uses a small offline multinomial Naive Bayes intent classifier with explicit Python tools and deterministic responses. It has no hosted LLM or general chat capability. G1 and G2 included. Bonus features include queue-depth radius expansion and a per-rider location rate limit. There is no route batching optimizer.

AI usage log, 21 Dec 2026 — OpenAI Codex generated the initial implementation, tests, simulator, Docker configuration and documentation from the supplied brief and ran local tests. Review the code, make your own changes and record further AI assistance and your verification before attesting to authorship. Keep genuine development history across the build period.
