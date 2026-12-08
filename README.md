# Service Monitoring API

A backend system that monitors publicly reachable HTTP services, tracks uptime, and delivers real-time observability through automated health checks and performance metrics.

---

## Overview

**Service Monitoring API** simulates a real-world observability platform. Register any publicly reachable HTTP endpoint and the system will continuously probe it on its own schedule, record response times, detect failures intelligently, and expose aggregated health data through a clean REST API.

> **Note:** there is no authentication yet (planned in the spec roadmap). Anyone who can reach the API can create, change and delete services, so don't expose it publicly as is. Expose it only with demo mode on (protected seeds, caps, rate limits and a daily reset), as the [live demo](#live-demo) does.

---

## Key Features

### Automated Health Checks

- Background scheduler (APScheduler) runs checks per service on its own configurable interval
- Each check records HTTP status code and response time
- `httpx` with configurable timeouts; checks run in scheduler background threads, so a slow target never blocks request handling

### Intelligent Status Detection

- Marks a service DOWN only after N consecutive failures (configurable `FAIL_THRESHOLD`)
- Avoids false positives from transient network blips
- Status reverts to UP as soon as a successful check is recorded

### Per-Service Scheduling

- Each service has its own `check_interval` (10s – 86400s)
- Scheduler jobs are created, updated, and removed dynamically as services are registered, updated, or deleted

### Metrics Collection & Aggregation

- Stores response time (`Float` precision) and HTTP status per check
- Time-range filtering (`?hours=24`) and `limit`/`offset` pagination on the metrics endpoint (newest first)
- Uptime percentage calculated over the last 24 hours
- Configurable retention: checks older than `METRICS_RETENTION_DAYS` (default 30) are deleted automatically in small batches, so storage stays bounded ([Configuration](#configuration))

### Full CRUD for Services

- Register, list, update (partial PATCH), and delete monitored services
- Deactivating a service (`is_active: false`) removes it from the scheduler without deleting its history
- Duplicate URL detection with 409 Conflict when a service is created

### URL Safety (SSRF Protection)

- Service URLs that point to non-public addresses (loopback, private networks, link-local and cloud metadata, reserved ranges, `localhost`) are rejected with 422
- Every check validates the destination again (protects against DNS rebinding) and connects only to validated public addresses
- Full rules in [docs/architecture.md](docs/architecture.md) §6

### Infrastructure

- Docker + Docker Compose with PostgreSQL health-check and proper `depends_on` condition
- Alembic migrations run automatically on container startup
- Docker `HEALTHCHECK` on the API container
- Consistent logging (timestamp, level, logger name) across all layers

---

## Tech Stack

| Layer | Technology |
|---|---|
| Web framework | FastAPI |
| Database | PostgreSQL 15 |
| ORM / migrations | SQLAlchemy 2 + Alembic |
| HTTP client | httpx |
| Scheduler | APScheduler 3 |
| Validation | Pydantic v2 + pydantic-settings |
| Containerization | Docker + Docker Compose |

---

## Architecture

```
app/
├── api/v1/          # Route handlers (services, metrics, status)
├── core/            # Settings via pydantic-settings
├── db/
│   ├── base.py      # Declarative base
│   ├── session.py   # Engine + session factory
│   └── models/      # SQLAlchemy ORM models
├── schemas/         # Pydantic request / response schemas
├── services/        # Business logic (monitor, status aggregation, URL safety)
├── workers/         # APScheduler lifecycle management
└── main.py          # App factory + lifespan
migrations/          # Alembic revisions
tools/               # schema_check: migration history vs models
```

For how a health check flows from the scheduler to a stored metric, and how UP/DOWN, average response time and uptime are derived, see [docs/architecture.md](docs/architecture.md).

---

## API Reference

All routes are prefixed with `/api/v1`.

### Services

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/services` | Register a new service |
| `GET` | `/services` | List all services (`?active_only=true`) |
| `GET` | `/services/{id}` | Get a single service |
| `PATCH` | `/services/{id}` | Update service config or toggle active state |
| `DELETE` | `/services/{id}` | Remove service and its metrics |

A URL that points to a non-public address returns **422**. A URL already used by another service returns **409** on create.

**POST /services body:**

```json
{
  "name": "My API",
  "url": "https://api.example.com/health",
  "expected_status": 200,
  "check_interval": 60
}
```

A create or update that would give two services the same URL returns `409` (`"A service with this URL already exists"`). Setting a field to `null` in `PATCH` returns `422`.

---

### Metrics

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/metrics/services/{id}` | Paginated metrics for a service |

**Query params:** `limit` (1–1000, default 100) · `offset` (≥ 0, default 0) · `hours` (1–8760, restrict to the last N hours). Results are ordered newest first.

---

### Status

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/status` | Aggregated health for all active services that have at least one check |

**Response:**

```json
{
  "total_services": 3,
  "up": 2,
  "down": 1,
  "services": [
    {
      "id": 1,
      "name": "My API",
      "url": "https://api.example.com/health",
      "status": "UP",
      "avg_response_time_ms": 142.5,
      "uptime_last_24h": 99.31
    }
  ]
}
```

---

### System

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/health` | Liveness probe |
| `GET` | `/` | API info as JSON. A browser (an `Accept` header that prefers HTML) is redirected to `/docs` instead (spec 006) |

`GET /` decides with the `Accept` quality values. A typical browser header prefers HTML and gets `307 Temporary Redirect` with `Location: /docs`. `curl`, httpx and other clients (`*/*`, `application/json`, no header) get the JSON. Both responses carry `Vary: Accept`. `HEAD /` answers 405, as before.

```bash
curl -s http://localhost:8000/                       # JSON
curl -sI -H 'Accept: text/html' http://localhost:8000/  # 307, location: /docs
```

---

## Running Locally

### With Docker (recommended)

```bash
git clone https://github.com/pedrofloresdev/service-monitoring-api.git
cd service-monitoring-api

cp .env.example .env       # review and adjust if needed

docker compose up --build
```

The container runs `python -m app.serve`, which applies the migrations and then starts the server. API is available at `http://localhost:8000`.

Interactive docs: `http://localhost:8000/docs`

---

### Without Docker

```bash
python -m venv venv && source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements-dev.txt               # runtime deps + dev tools (Python 3.11)

cp .env.example .env    # then set DATABASE_URL to your PostgreSQL
python -m app.serve     # runs the migrations, then the server
```

For development with auto-reload (demo mode off only): `alembic upgrade head && uvicorn app.main:app --reload`.

---

## Quality Checks

Tool configuration lives in `pyproject.toml`. Install the dev tools with `pip install -r requirements-dev.txt`, then:

| Check | Command |
|---|---|
| Lint | `ruff check .` |
| Format | `ruff format .` (check only: `ruff format --check .`) |
| Type check | `mypy` (strict mode, `app/`, `tests/` and `tools/`) |
| Tests + coverage floor | `pytest` (fails if coverage of `app/` drops below the floor in `pyproject.toml`) |

### PostgreSQL checks (migrations)

The default test suite runs on in-memory SQLite. Two extra checks need a real PostgreSQL server, given as an admin URL where databases can be created and dropped:

```bash
cp .env.example .env    # if you have no .env yet (docker compose needs it)
docker compose up -d db
export TEST_POSTGRES_URL=postgresql://postgres:postgres@localhost:5432/postgres

python -m tools.schema_check     # migration history vs models: exit 0 = identical, 1 = differences
pytest -m postgres --no-cov      # migration behavior and endpoints on the migrated schema
```

`TEST_POSTGRES_URL` is a tooling variable, not an app setting. Without it, both commands fail with these instructions instead of passing silently.

### Continuous integration

GitHub Actions (`.github/workflows/ci.yml`) runs five independent jobs on every pull request to `master` and on every push to `master`. Each job reports its own status: `lint`, `format`, `typecheck`, `test` and `migrations`. The `migrations` job runs the PostgreSQL checks against a disposable PostgreSQL 15 container. All five are required status checks on `master` (branch protection ruleset), so a pull request can't be merged while any of them fails.

### How changes are made

Every change follows Spec-Driven Development: an approved spec in `specs/NNN-name/`, then a plan, small tasks, test-first implementation and a validation report with evidence. See [docs/workflow-guide.md](docs/workflow-guide.md).

### Upgrading an existing database

Migration `a62134b6f191` (spec 001) fixes a bug where checks were stored without a timestamp on PostgreSQL. It **deletes** those legacy metrics, because their real time is unknown and they could not be shown, and logs how many it deleted (`Deleted N legacy metric(s) with NULL checked_at`). Back up the database before running `alembic upgrade head`. If any metric has an empty or invalid status, the migration stops without changing anything.

Migration `30fbc6a1211a` (spec 003a) adds the `services.origin` column used by demo mode. Existing services become `ordinary`; no data is removed.

---

## Configuration

All settings are loaded from `.env` via `pydantic-settings`. `.env.example` lists exactly these, plus the demo-mode settings in [Running a public demo](#running-a-public-demo).

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | *(required)* | PostgreSQL connection string |
| `FAIL_THRESHOLD` | `3` | Consecutive failures before marking a service DOWN |
| `CHECK_TIMEOUT_SECONDS` | `10` | HTTP request timeout per check |
| `RESOLUTION_TIMEOUT_SECONDS` | `2` | Maximum time to resolve a service hostname (IPv4 and IPv6 together) on create/update and before every check; decimal, > 0 and <= 30 |
| `METRICS_RETENTION_DAYS` | `30` | Days of stored checks kept; older checks are deleted automatically. At least `FAIL_THRESHOLD` + 1, at most 3650 |
| `METRICS_CLEANUP_INTERVAL_MINUTES` | `60` | Minutes from the end of one cleanup run to the start of the next, and the longest a run keeps starting batches (5–1440) |
| `METRICS_CLEANUP_BATCH_SIZE` | `1000` | Checks deleted per batch (100–100000) |
| `METRICS_CLEANUP_BATCH_PAUSE_SECONDS` | `0.1` | Pause after each full batch; decimal, 0–10 |
| `METRICS_CLEANUP_STATEMENT_TIMEOUT_SECONDS` | `30` | Longest time one batch may take on PostgreSQL (1–300) |

Whole-number settings accept decimal digits only (`30`, not `30.0` or ` 30`). An invalid value stops the app at startup with an `Invalid settings` message naming the setting.

**Metrics retention (spec 005).** A cleanup runs in the background once at startup, then one cleanup interval after each run ends. It deletes checks older than the retention period in small batches, so requests and checks keep working. Each run logs a start line with its cutoff, and an end line with the number deleted, its outcome and duration. A failure logs the error type only, and the next run retries. What this means for readers of the API:
- **History covers the retention period**, plus the checks waiting for the next run: at most about two cleanup intervals more, or more if runs are skipped or fail.
- **The average response time** in `GET /api/v1/status` covers the stored checks, not all history. The UP/DOWN rule and the 24-hour uptime work as before, because the shortest period is longer than a day and keeps more than `FAIL_THRESHOLD` checks per active service.
- **A service whose checks have all expired** is missing from `GET /api/v1/status` until its next check. That happens, for example, after the app was stopped for longer than the period, and it is the same as a new service with no checks.
- **Disk space** may not shrink right away. PostgreSQL reuses the freed space over time.
- **The period is exact up to the difference between clocks.** The cutoff follows the application's clock, while check times are set by the database's clock.
- **Several API processes on PostgreSQL** run one cleanup at a time, through a session lock. The others log a skip line. This needs a direct (non-pooled) PostgreSQL endpoint, like demo mode.

The default `check_interval` for a new service (60 seconds) is fixed in code, not a setting; each service can set its own interval (10–86400 seconds).

**Container-only variables** (not read by the application, so not in `.env.example`):

| Variable | Default | Description |
|---|---|---|
| `PORT` | `8000` | Port the server listens on, read by `python -m app.serve` (1–65535) and by the Dockerfile `HEALTHCHECK` |
| `WEB_CONCURRENCY` | `1` | Number of server worker processes, read by uvicorn as before. Must be 1 (or unset) in demo mode |

With `docker compose`, the API container's `DATABASE_URL` is set in `docker-compose.yml` and overrides the value from `.env`.

---

## Live demo

Try the API without installing anything: **https://service-monitoring-api-demo.onrender.com** (interactive docs: [/docs](https://service-monitoring-api-demo.onrender.com/docs)).

What to expect as a visitor:
- **Example services** are seeded and protected (`403` on change or delete). Their history comes only from real checks.
- **Your own services:** at most 20 visitor services in total, 3 per host and 3 per client, each checked at most every 300 s.
- **Rate limits** per client: 60 requests per minute, 10 writes per minute (`429` with `Retry-After`).
- **Daily reset at 00:00 UTC:** visitor services and their checks are removed, and the example services are re-applied. Please don't enter personal data.
- **Free tiers:** the demo sleeps after 15 minutes without visitors. The first request after that takes up to about **20 s** (measured 12 to 18 s at go-live); if it fails, retry after that. It may also be temporarily unavailable.
- **Gaps:** status and uptime figures cover only the time the demo was awake. A reset missed while asleep runs when it wakes.
- **Privacy:** the hosting platform's infrastructure may log client addresses. The application itself never stores or logs them, and the database sees only the host, not you.

To run the same demo yourself, see [Running Locally](#running-locally) and the next section.

## Running a public demo

> Demo mode gives you protected example services and capped visitor writes (spec 003a) in a single enforced process (spec 003d), with visitor data removed periodically (spec 003c) and per-client rate limits (spec 003b). Before deploying publicly, set the proxy hop count for your host (see "Rate limits"). Start-first platforms are supported (see "One process only"). The project's own public demo setup is in [`docs/deployment.md`](docs/deployment.md).

Turn it on in `.env` and list the example services:

```bash
DEMO_MODE=true
DEMO_SEED_SERVICES=[{"name": "Example", "url": "https://example.com/", "check_interval": 60}]
```

| Variable | Default | Description |
|---|---|---|
| `DEMO_MODE` | off | `true`/`false` (also `1`/`0`, `yes`/`no`, `on`/`off`). Any other value stops startup |
| `DEMO_SEED_SERVICES` | required | JSON array of 1–20 services: `name`, `url`, optional `expected_status` and `check_interval` |
| `DEMO_GLOBAL_VISITOR_CAP` | `20` | Visitor services allowed at once (1–1000) |
| `DEMO_PER_HOST_VISITOR_CAP` | `3` | Visitor services allowed per host (1–1000, at most the global cap) |
| `DEMO_MIN_CHECK_INTERVAL_SECONDS` | `300` | Minimum check interval for visitor services, also their default (10–86400) |

The `DEMO_*` settings are read only while demo mode is on; any invalid value stops startup with a message naming it.

What changes while it is on:

- The seed services are created (or adopted, if their URL already exists) at startup and checked immediately. They return `403` on `PATCH` and `DELETE`. Their history comes only from real checks.
- Every other existing service is protected too (`403`), so nothing you registered before can be changed by visitors.
- Visitors can create services (default interval 300 s), and change or delete those visitor services. Caps return `409`, an interval below the minimum returns `422`.

Full reference, including the error order and edge cases: [docs/architecture.md §7](docs/architecture.md#7-demo-mode-spec-003a).

### One process only

Demo mode must be started with `python -m app.serve` (the container does this); any other start, auto-reload or more than one worker is refused. The start command takes a PostgreSQL lock before migrating, so only one process per database runs demo mode:

- A second process waits up to `DEMO_LOCK_WAIT_SECONDS` for the first to stop, then refuses. While it waits, it answers `/health` (and 503 with `Retry-After` to everything else), so platforms that start the new version before stopping the old one can switch over. They must stop the old one within the lock wait.
- `WEB_CONCURRENCY` must be 1 or unset (some platforms set it), and the database must be PostgreSQL 14 or later, reached directly, not through a transaction-pooling proxy. A holder that vanishes without closing its connection loses the lock within three heartbeat intervals (30 s by default), even behind a proxy such as Neon's.
- If the lock is lost (database restart, network failure), the process exits with status 1 within the heartbeat timeout plus 2 seconds and the platform restarts it. The old process may overlap a new one by up to heartbeat interval + timeout + 2 s.
- Worst-case startup is about 157 s with the defaults; the container's healthcheck start period is 180 s.

| Variable | Default | Description |
|---|---|---|
| `DEMO_LOCK_WAIT_SECONDS` | `60` | How long a second process waits for the lock (0–3600; 0 = one attempt) |
| `DEMO_LOCK_HEARTBEAT_SECONDS` | `10` | How often the lock is confirmed (1–300) |
| `DEMO_LOCK_TIMEOUT_SECONDS` | `5` | Heartbeat timeout (1–60, below the heartbeat interval) |
| `DEMO_LOCK_KEEPALIVE_SECONDS` | `30` | The database notices a dead lock connection within this time (10–600) |
| `DEMO_LOCK_NAME` | `service-monitoring-api-demo` | Lock name; use different names when staging and production share a database |

Full reference, including messages and exit statuses: [docs/architecture.md §8](docs/architecture.md#8-single-process-and-start-command-spec-003d).

### Periodic reset

Every visitor service and its checks are removed at fixed UTC slots: daily at 00:00 UTC by default (`anchor + k × interval`, counted from 1970-01-01, so 168 h means weekly on Thursdays). Seeded and ordinary services keep their history.

- The first start of demo mode on a database, and a start after downtime across a slot, run one catch-up reset. A failed reset is retried every `DEMO_RESET_RETRY_MINUTES`.
- A reset holds the database for under twice `DEMO_RESET_MAX_SECONDS`; in practice it takes well under a second.
- During a reset, reads are served normally; writes wait up to `DEMO_RESET_WRITE_WAIT_SECONDS`, then get `503` with `Retry-After` (also at once when too many are waiting). A `503` still counts toward the rate limit of spec 003b.
- `GET /` shows the notice and the next reset time (in the JSON that non-browser clients get; browsers are redirected to `/docs`, spec 006):

```json
{"name": "Service Monitoring API", "version": "1.0.0", "docs": "/docs",
 "demo_notice": "Demo data resets every 24 hours.", "next_reset_at": "2026-11-29T00:00:00Z"}
```

| Variable | Default | Description |
|---|---|---|
| `DEMO_RESET_INTERVAL_HOURS` | `24` | Hours between reset slots (1–168) |
| `DEMO_RESET_ANCHOR` | `00:00` | UTC time of day the slots are counted from (`HH:MM`) |
| `DEMO_RESET_POLL_SECONDS` | `60` | How often a missed or due reset is looked for (10–3600) |
| `DEMO_RESET_RETRY_MINUTES` | `10` | Delay before a failed reset is retried (1–1440) |
| `DEMO_RESET_MAX_SECONDS` | `30` | Database time limit per reset statement (1–600) |
| `DEMO_RESET_WRITE_WAIT_SECONDS` | `5` | How long a write waits for a reset before `503` (1–60) |
| `DEMO_RESET_MAX_WAITING_WRITES` | `10` | Writes allowed to wait at once (1–100) |

Reset deletion of visitor checks is an owner-approved exception to the constitution (see `docs/constitution.md`). Full reference: [docs/architecture.md §9](docs/architecture.md#9-periodic-reset-spec-003c).

### Rate limits

Each client gets a request budget over a sliding window, with a smaller budget for writes (POST, PUT, PATCH, DELETE), and may hold at most `DEMO_PER_CLIENT_VISITOR_CAP` visitor services (`409` beyond that, released on delete and at each reset).

- Too many requests get `429` with `Retry-After` and a message naming the exceeded limit. Requests answered `429` don't count.
- `/health` is never limited: **point platform health probes at `/health`**. Everything else counts, including `GET /` and the docs.
- **Behind a proxy**, set `DEMO_TRUSTED_PROXY_HOPS` to the number of proxies that append `X-Forwarded-For` (usually 1) and make the app reachable only through them. Left at 0, every visitor shares the proxy's address and one budget; at 0, `X-Forwarded-For` is ignored, so it can't be forged.
- IPv6 clients are grouped by `DEMO_IPV6_PREFIX_LENGTH` (default /64). A client without an IP address (for example a Unix socket) is `unknown`.
- Limits and attribution are kept in memory in the single demo process and reset on restart. With the defaults, 10,000 clients use about 35 MB; the client idle longest is dropped first beyond `DEMO_RATE_MAX_CLIENTS`. Client addresses are never stored or logged (the server's access log is off in demo mode).

| Variable | Default | Description |
|---|---|---|
| `DEMO_RATE_GENERAL_LIMIT` | `60` | Requests per client per window (1–1000) |
| `DEMO_RATE_GENERAL_WINDOW_SECONDS` | `60` | General window (1–3600) |
| `DEMO_RATE_WRITE_LIMIT` | `10` | Write requests per client per window (1–1000) |
| `DEMO_RATE_WRITE_WINDOW_SECONDS` | `60` | Write window (1–3600) |
| `DEMO_PER_CLIENT_VISITOR_CAP` | `3` | Visitor services per client (1 to `DEMO_GLOBAL_VISITOR_CAP`) |
| `DEMO_TRUSTED_PROXY_HOPS` | `0` | Proxies in front of the app that append `X-Forwarded-For` (0–10) |
| `DEMO_MAX_FORWARDED_ENTRIES` | `100` | `X-Forwarded-For` entries read, from the right (10–1000) |
| `DEMO_IPV6_PREFIX_LENGTH` | `64` | IPv6 grouping prefix (32–128) |
| `DEMO_RATE_MAX_CLIENTS` | `10000` | Clients tracked at once (100–100000) |

Full reference: [docs/architecture.md §10](docs/architecture.md#10-rate-limiting-and-client-identification-spec-003b).

---

## What This Project Demonstrates

| Skill | Where |
|---|---|
| Background job scheduling | `app/workers/scheduler.py` — per-service APScheduler jobs |
| Fault-tolerant status logic | `app/services/monitor.py` + `status.py` — failure thresholds |
| Clean API design | Typed request/response schemas, proper HTTP status codes, 409/404 handling |
| ORM + migrations | SQLAlchemy 2 models, Alembic versioned migrations |
| Time-series data | Indexed `checked_at`, time-range queries, uptime aggregation |
| Resource management | Session lifecycle in background threads, scheduler shutdown on app teardown |
| Docker best practices | Health checks, `depends_on` conditions, `.dockerignore`, migrations on container start |
| Security | SSRF protection: non-public destinations rejected on registration and blocked before every check |
| Quality and process | Strict typing, linting, coverage floor, CI with five required checks, Spec-Driven Development |
| Configuration management | `pydantic-settings` for type-safe, validated env vars |

---

## Author

**Pedro Flores** — Backend Developer (Python · FastAPI · PostgreSQL)

Portfolio: [github.com/pedrofloresdev](https://github.com/pedrofloresdev)
