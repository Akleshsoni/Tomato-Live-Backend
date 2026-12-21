# Tomato Live · Reliability lab

This guide covers the optional PostgreSQL backend and local simulator added after the original SQLite walkthrough. Existing API routes remain unchanged. See [local setup](README.md#run-the-project).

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

Run the local setup in the README with evaluation enabled, using a fresh database for each workload. In another terminal with the same webhook secret, run one command. In a third terminal run the viewer and visit http://127.0.0.1:8765.

```bash
python simulate.py --orders 300 --window 120 --report run.json
# Alternative on a fresh database
python simulate.py --orders 500 --report run.json
# Viewer
python dashboard.py run.json
```

The viewer reads only the selected local snapshot. Pending counts ready orders awaiting acceptance, including outstanding offers. Pause freezes the view while the workload continues. Rider pings are synthetic. ETA comes from a sampled customer tracking stream. Never run the simulator against production data.

For the PostGIS integration suite set `TEST_DATABASE_URL` to a disposable PostGIS database with permission to create schemas. Run `python -m unittest -v test_api`. Without this variable the tests use temporary SQLite databases. CI runs both suites. Each test uses its own schema or file.

## Recovery and deployment boundaries

Startup reconciles READY orders without riders against the jobs table before the worker starts. Existing timers win. Missing timers use the open offer deadline or the current time. The restart test kills the API process, removes a timer from the test database, and checks the original offer and paid state after startup. Persistent database storage is required.

PostGIS uses geography in longitude/latitude order, a partial GiST index for riders, ST_DWithin in metres and spherical nearest-neighbour ordering with a sequence tie breaker. SQLite uses bounding boxes and Haversine. Boundary distances can differ slightly. Synchronous database calls make network latency significant. Keep the application near the database and restart the process if its single connection is lost.
* SQLite serializes writes using BEGIN IMMEDIATE. PostgreSQL uses transaction-scoped advisory lock 79823511 across all app writers. This favors consistency over parallel throughput.

AI-assisted revision on 21 Dec 2026 added the PostGIS option, recovery checks, simulator metrics, local viewer and CI configuration. Six contract tests passed locally on each database.
