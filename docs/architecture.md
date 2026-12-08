# Architecture

How the Service Monitoring API is built: the components, how one health check travels from the scheduler to a stored metric, and how the aggregated status is derived from those metrics.

## 1. Components

```mermaid
flowchart LR
    client([HTTP client]) --> api

    subgraph app["FastAPI application (app/)"]
        api["API layer<br/>app/api/v1<br/>services · metrics · status"]
        schemas["Schemas<br/>app/schemas<br/>request/response validation"]
        logic["Business logic<br/>app/services<br/>monitor.py · status.py · url_safety.py"]
        db["Persistence<br/>app/db<br/>engine · SessionLocal · ORM models"]
        sched["Scheduler<br/>app/workers/scheduler.py<br/>APScheduler BackgroundScheduler"]
        cfg["Settings<br/>app/core/config.py"]
    end

    api --> schemas
    api --> logic
    api --> db
    api -- "schedule / unschedule" --> sched
    sched -- "check_service_by_id(id)" --> logic
    logic --> db
    logic -- "DNS lookup" --> dns([System resolver])
    logic -- "httpx GET to a validated public IP" --> target([Monitored service])
    db --> pg[(PostgreSQL)]
    cfg -.-> logic
    cfg -.-> db
```

| Component | Location | Responsibility |
|---|---|---|
| API layer | `app/api/v1/` | Thin route handlers: validate input through schemas, run the URL safety check on create/update (§6), load or persist rows, keep the scheduler in sync with service CRUD, return response schemas. |
| Root routes | `app/main.py` | `GET /health` (liveness) and `GET /` (API info). `GET /` redirects a browser to `/docs` (`app/services/negotiation.py`, spec 006) and gives everyone else the JSON. |
| Schemas | `app/schemas/` | Pydantic models for every request and response (`ServiceCreate`, `ServiceUpdate`, `ServiceResponse`, `MetricsPage`, `SystemStatus`, ...). |
| Business logic | `app/services/monitor.py` | Runs one HTTP check (`check_service`), runs a scheduled check end to end (`check_service_by_id`), counts recent consecutive failures (`get_consecutive_failures`). |
| | `app/services/status.py` | Aggregates the status of all active services (`get_services_status`). |
| | `app/services/url_safety.py` | URL safety (spec 002, §6): blocked range table, host classification, resolver with a deadline, create/update hostname check, error redaction. |
| Persistence | `app/db/` | SQLAlchemy 2.0 engine and sync `SessionLocal`, the `get_db` request dependency, and the `Service` and `Metric` ORM models. Schema changes only through Alembic (`migrations/`). |
| Scheduler | `app/workers/scheduler.py` | One APScheduler interval job per active service (`service_<id>`), started and stopped with the app. |
| Settings | `app/core/config.py` | `pydantic-settings` values loaded from the environment / `.env` (see §5). |

### Data model

| Table | Columns (main) | Notes |
|---|---|---|
| `services` | `id`, `name`, `url` (unique), `expected_status` (default 200), `check_interval` seconds (default 60), `is_active` (default true), `created_at` | |
| `metrics` | `id`, `service_id` → `services.id` (`ON DELETE CASCADE`), `status` (`UP`/`DOWN`), `status_code`, `response_time_ms`, `error_message`, `checked_at` (timezone-aware, indexed) | One row per check. Deleting a service deletes its metrics. |

## 2. Lifecycle and scheduler sync

- **Process start**: the API is started with `python -m app.serve`, which runs the migrations and then the server (§8).
- **Startup** (FastAPI `lifespan`): `start_scheduler()` opens its own `SessionLocal()`, loads every active service, adds one interval job per service (`trigger="interval"`, `seconds=check_interval`, `replace_existing=True`), closes the session and starts the `BackgroundScheduler`. The first check of a job runs one interval after it is scheduled (seeded demo services also get an immediate first check, §7). Request schedule changes and the reconciliation after a demo reset take turns on one lock (§9).
- **Startup, last step:** `start_cleanup_worker()` starts the metrics-cleanup thread, whose first run happens in the background (§13).
- **Shutdown**: `stop_cleanup_worker()` first (no further cleanup batch), then `stop_scheduler()` shuts the scheduler down without waiting for running jobs.
- **CRUD keeps jobs in sync** (`app/api/v1/services.py`):

| Request | Scheduler effect |
|---|---|
| `POST /services` | `schedule_service` for the new service |
| `PATCH /services/{id}` | if the service is active after the update: `schedule_service` (replaces the job, picking up a new interval); otherwise `unschedule_service` |
| `DELETE /services/{id}` | the row (and its metrics) is deleted, then `unschedule_service` |

## 3. One health check, step by step

```mermaid
sequenceDiagram
    participant S as APScheduler thread
    participant M as monitor.check_service_by_id
    participant DB as SessionLocal (own session)
    participant R as System resolver
    participant H as httpx.Client
    participant T as Monitored service

    S->>M: check_service_by_id(service_id)
    M->>DB: open session, load active service by id
    alt service missing or inactive
        M-->>S: return (nothing stored)
    else service found
        alt reserved name or non-public IP literal
            M->>M: DOWN "unsafe destination: host is not a public address"
        else hostname
            M->>R: resolve IPv4 + IPv6 (deadline = RESOLUTION_TIMEOUT_SECONDS)
            R-->>M: addresses returned in time
            Note over M: no address: DOWN "resolution failed: ..."<br/>any non-public: DOWN "unsafe destination: host resolves to a non-public address"
        end
        opt destination validated
            M->>H: GET to each validated IP in turn (Host header, TLS SNI and certificate check use the hostname)
            H->>T: HTTP request (no proxy, no redirects)
            T-->>H: response or error
            H-->>M: status code / exception
        end
        M->>DB: add Metric(status, status_code, response_time_ms, error_message) and commit
    end
    Note over M,DB: on any error: rollback and log. The session is always closed.
```

Rules applied by `check_service`:

- **UP** if the response status code equals the service's `expected_status`; otherwise **DOWN** (status code still stored).
- Any exception (connection error, timeout, invalid URL, ...) gives **DOWN** with `status_code = null`, `response_time_ms = null` and the error text truncated to 500 characters. Resolved IP addresses in the text are replaced by the hostname.
- A blocked or unresolvable destination (§6) gives **DOWN** the same way, with a fixed message, and no request is sent.
- `response_time_ms` is measured with a monotonic clock from the start of the check (including name resolution) to the response, in milliseconds rounded to 2 decimals.
- `checked_at` is set by the database (`server_default = now()`).

Each job runs in a scheduler background thread, so it opens and closes its **own** session; request sessions (`get_db`) are never shared with jobs. A failing or slow check never reaches the API: the resolution timeout, the shared connect budget and the per-read/write timeout bound it, and every exception is caught and logged.

## 4. Status derivation (`GET /api/v1/status`)

`get_services_status` looks at **active** services, ordered by `created_at`:

1. A service with **no metrics yet is left out** of the response and is not counted in `total_services`.
2. **UP / DOWN**: `get_consecutive_failures` reads the latest `FAIL_THRESHOLD` metrics (newest first) and counts DOWN metrics until the first UP. The service is **DOWN** if that count reaches `FAIL_THRESHOLD` (that is, the last `FAIL_THRESHOLD` checks all failed), otherwise **UP**. One successful check makes it UP again.
3. **Average response time**: SQL `AVG(response_time_ms)` over **all** of the service's stored metrics, which since spec 005 means the retention period (§13) (null values from failed checks are ignored), rounded to 2 decimals; `0.0` when there is no value.
4. **24h uptime**: metrics with `checked_at` in the last 24 hours (UTC); `UP count / total × 100`, rounded to 2 decimals; `0.0` when there are none.
5. `up` and `down` count the included services by derived status; `total_services` is the number of included services.

Metrics for a single service are also exposed through `GET /api/v1/metrics/services/{id}`: newest first, paginated with `limit` (1–1000, default 100) and `offset`, optionally restricted to the last `hours` (1–8760).

## 5. Settings

| Setting | Default | Used by |
|---|---|---|
| `DATABASE_URL` | required | Engine (`app/db/session.py`) and Alembic (`migrations/env.py`) |
| `FAIL_THRESHOLD` | `3` | UP/DOWN rule (§4) |
| `CHECK_TIMEOUT_SECONDS` | `10` | Per-read/write timeout of a check, and the connect budget shared by all its connection attempts (§3, §6) |
| `RESOLUTION_TIMEOUT_SECONDS` | `2` | Deadline for resolving a service hostname, IPv4 and IPv6 together, on create/update and before every check (§6). Decimal, `> 0` and `<= 30`; an invalid value stops the app at startup. |
| `METRICS_RETENTION_DAYS`, `METRICS_CLEANUP_*` | see §13 | Metrics retention (§13) |

**Known gap:** the default check interval (60 seconds) is a fixed value in the request schema and the ORM model, not a setting. Each service can still set its own `check_interval` (10–86400 seconds).

## 6. URL safety (spec 002)

The API never sends a check to a non-public address, so it cannot be used to probe its own host, the internal network or link-local cloud metadata (SSRF).

**Blocked range table.** Derived from the IANA IPv4/IPv6 Special-Purpose Address Registries ("Globally Reachable = False", as of 2026-11-12); `*` marks additions. A whole block is blocked even where the registry marks a sub-block as reachable.

| IPv4 | | IPv6 | |
|---|---|---|---|
| `0.0.0.0/8` | this network | everything outside `2000::/3` * | `::`, `::1`, `64:ff9b:1::/48`, `100::/64`, `fc00::/7`, `fe80::/10`, `fec0::/10`, `ff00::/8`, ... |
| `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16` | private | `2001::/23` | IETF assignments, incl. Teredo `2001::/32` |
| `100.64.0.0/10` | shared (CGNAT) | `2001:db8::/32`, `3fff::/20` | documentation |
| `127.0.0.0/8` | loopback | `2002::/16` * | 6to4 |
| `169.254.0.0/16` | link-local, incl. `169.254.169.254` | `5f00::/16` | SRv6 SIDs |
| `192.0.0.0/24` | IETF assignments | | |
| `192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24` | documentation | | |
| `192.88.99.0/24` * | 6to4 relay anycast | | |
| `198.18.0.0/15` | benchmarking | | |
| `224.0.0.0/4` * | multicast | | |
| `240.0.0.0/4` | reserved, incl. `255.255.255.255` | | |

**Embedded-IPv4 forms** are judged by the IPv4 in their last 32 bits: IPv4-mapped `::ffff:0:0/96`, IPv4-compatible `::/96` (except `::` and `::1`), and well-known NAT64 `64:ff9b::/96` * (so DNS64 networks keep working). **Reserved names**: `localhost` and `*.localhost`, with any trailing dots, rejected by name without DNS. All rules apply to the host after URL normalization (lower case, IDNA, IPv4 notations such as `2130706433` or `127.1` rewritten to dotted form).

**On create/update** (`POST /services`, `PATCH /services/{id}` with `url`, even when unchanged):

1. Request validation (`app/schemas/services.py`): a reserved name or non-public IP literal is rejected, together with any other field errors, before the service lookup (so before 404).
2. Handler (`ensure_registration_allowed`): a hostname is resolved after the service lookup and before the duplicate check (so after 404, before 409). Any non-public address rejects the request. A hostname that does not resolve is accepted; every check validates it again. The lookup runs on a worker thread, so the rest of the API keeps answering.

Both rejections return `422` in the request-validation format, with no change to the service or its schedule:

```json
{"detail": [{"type": "url_not_allowed", "loc": ["body", "url"],
             "msg": "Destination not allowed: the URL host is not a public address",
             "input": "<URL as submitted>"}]}
```

**Before every check** (§3) the destination is decided again, so a hostname whose DNS changes after registration (DNS rebinding) is caught:

| Case | Stored check (DOWN, no status code, no response time) |
|---|---|
| Reserved name or non-public IP literal | `unsafe destination: host is not a public address` |
| Hostname with any non-public address | `unsafe destination: host resolves to a non-public address` |
| Hostname with no address within the deadline | `resolution failed: <host>: <timed out / name not found / lookup failed>` |

Otherwise the check connects only to the validated addresses (IPv4 first), trying them until one connects; all attempts share one connect budget (`CHECK_TIMEOUT_SECONDS`), and only TCP-level failures move on to the next address. The `Host` header, TLS SNI and certificate verification keep the original hostname. Redirects are never followed. Proxy settings and `.netrc` from the environment are ignored; custom CA settings (`SSL_CERT_FILE`, `SSL_CERT_DIR`) are still honored. Error texts never contain a resolved IP address.

Existing services are never changed, deactivated or deleted because of their URL: a stored unsafe service stays scheduled and its checks are recorded as blocked (DOWN). Not covered: an allow-list for private networks, provider endpoints on public addresses (for example `168.63.129.16`), checks through a proxy.

## 7. Demo mode (spec 003a)

Demo mode lets the API run as a demo with example services that visitors can look at but not change, plus a small, capped space where visitors can add their own services. It is off by default. Demo mode runs only under the project start command, which guarantees a single process (spec 003d, §8), visitor data is removed at fixed UTC slots (spec 003c, §9), and every client has rate limits and a per-client visitor-service cap (spec 003b, §10). Together, specs 003a to 003d make the API deployable as a public demo; follow the deployment notes in §8 and §10.

### Settings

`DEMO_MODE` is always read. The other settings are read and validated only while it is on, so a malformed value never matters while demo mode is off. Any invalid value stops startup, and every error is reported at once, naming the variable.

| Setting | Default | Valid values |
|---|---|---|
| `DEMO_MODE` | off | `true`, `1`, `yes`, `on` / `false`, `0`, `no`, `off` (any case). Unset means off; anything else, including an empty value, stops startup |
| `DEMO_SEED_SERVICES` | required | JSON array of 1 to 20 seed definitions (below) |
| `DEMO_GLOBAL_VISITOR_CAP` | `20` | Integer 1–1000 |
| `DEMO_PER_HOST_VISITOR_CAP` | `3` | Integer 1–1000, not greater than the global cap (the error names both variables) |
| `DEMO_MIN_CHECK_INTERVAL_SECONDS` | `300` | Integer 10–86400 |

**Seed definition**: `{"name": ..., "url": ..., "expected_status": ..., "check_interval": ...}`. `name` (1–100 characters) and `url` are required; `expected_status` (100–599) and `check_interval` (10–86400, the demo minimum does not apply) are optional and default to the API's defaults. The URL follows the API's own rules and must not contain user information. Unknown keys, wrong JSON types (for example `"60"` or `true` for a number) and two definitions with the same normalized URL are errors. Errors name `DEMO_SEED_SERVICES` and the definition by its 1-based position (plus its name when the name is valid), and never contain credentials or resolved addresses. Duplicate names are allowed.

### Service origin

Every service stores an `origin` (column `services.origin`, migration `30fbc6a1211a`): `seeded`, `visitor` or `ordinary`. Existing services became `ordinary`. When demo mode is turned on, every service that isn't a visitor or seeded service is therefore ordinary and protected; services kept from an earlier demo period keep their origin. With demo mode off nothing is seeded, capped or protected, and origins are kept.

### Startup

1. Load and validate the settings, then check every seed URL with the spec 002 rules (§6). All seed hostnames are resolved at the same time, so this takes about one `RESOLUTION_TIMEOUT_SECONDS`. A hostname resolving to a non-public address stops startup; an unresolvable one is accepted.
2. Seed in one transaction (`app/services/demo_seeding.py`), matching services by normalized URL:
   - a missing seed is created;
   - a stored service with the seed's normalized URL is adopted whatever its origin: name, expected status and interval are corrected, it is reactivated, origin becomes `seeded`, and its checks are kept. If several match (legacy forms of one URL), the lowest id is adopted and the others are logged as a warning;
   - a `seeded` service whose URL is no longer in the list becomes `ordinary`;
   - a stored URL that can't be parsed matches nothing and is logged.

   Any failure stops startup; the API never serves half-seeded.
3. Start the scheduler as usual (§2), plus one immediate first check per seeded service (`first_check_<id>`, a one-off job with `misfire_grace_time=None`). These are never skipped as late, even when 20 slow seeds wait for the 10 check workers. All other jobs keep the scheduler defaults.

Seeded services get no generated, backfilled or altered metrics; their history comes only from real checks.

### Writes while demo mode is on

| Service | `PATCH` / `DELETE` |
|---|---|
| seeded | `403 {"detail": "Seeded demo services cannot be changed."}`, even for an empty body |
| ordinary | `403 {"detail": "This service cannot be changed while demo mode is on."}` |
| visitor | allowed to anyone (there are no accounts) |

- **Create**: the new service has origin `visitor`. Without `check_interval` it gets the demo minimum (default 300) instead of 60.
- **Minimum interval**: a `check_interval` below the demo minimum on create, or on an update of a visitor service (even if equal to the current value), gives `422` with one entry: `{"type": "demo_interval_too_low", "loc": ["body", "check_interval"], "msg": "In demo mode the check interval must be at least 300 seconds", "input": <value>}`. A value outside 10–86400 fails request validation first.
- **Caps** (`409`): a create when visitor services are at the global cap: `Demo limit reached: at most <G> visitor services at a time.` A create, or an update that changes a visitor service's cap host, when the other visitor services on that host are at the per-host cap: `Demo limit reached: at most <H> visitor services for host <host>.` The **cap host** is the URL's host in its normalized form (lower-cased, internationalized names in punycode such as `xn--bcher-kva.example`), without brackets, port or trailing dot (`http://example.com/` and `https://EXAMPLE.com.:8443/x` share one). Seeded and ordinary services don't count. If the owner lowers a cap, services already above it stay.
- **Atomic caps**: caps are checked before the hostname lookup and checked again in the transaction that stores the change, serialized with a PostgreSQL transaction-level advisory lock (`pg_advisory_xact_lock`), with no network lookup inside it. No concurrency of requests, even across several processes, adds a visitor service beyond a cap.

**Error order** (the first that applies wins; a rejected request changes nothing, schedule included):

- Create: 422 request validation (including spec 002's literal check) → 422 demo minimum interval → 409 global cap → 409 per-client cap (spec 003b, §10) → 409 per-host cap → 422 spec 002 hostname check → 409 duplicate URL.
- Update: 422 request validation → 404 → 403 → 422 demo minimum interval → 409 per-host cap → 422 spec 002 hostname check → 409 duplicate URL.
- Delete: 422 request validation → 404 → 403.

The only exception is a race: a cap filled by another request during the hostname lookup gives the cap 409 from the re-check.

### Changes that apply with demo mode off too

- **Duplicate URL is always 409** `{"detail": "A service with this URL already exists"}`, on create and update. Normalized URLs are compared first, which also catches legacy rows stored in another form (`http://Example.com`); a race is caught by the unique index on commit and reported the same way. Other database errors are not reported as duplicates, and an update keeping its own URL is fine. Before, a duplicate on update gave 500.
- **`null` on a required field in `PATCH`** (`name`, `url`, `expected_status`, `check_interval`, `is_active`) gives 422 with one entry per field, `{"type": "null_not_allowed", "msg": "<field> cannot be null", ...}`, instead of 500.
- Scheduling happens only after a successful commit, so a failed update or delete leaves the schedule as it was.

### Edge cases

- A visitor service on a seeded service's URL: 409 duplicate. On a seeded service's host: allowed up to the per-host cap.
- A transient DNS answer making a seed resolve to a non-public address stops startup; restart once DNS is correct.
- Restarts never duplicate seeds or reset their history, and each restart gives seeds an immediate check.
- `http://example.com/` and `http://example.com./` are different normalized URLs, so both may exist; they share one cap host, so the per-host cap limits them together.
- Aliases of one target (another hostname, a CNAME, the IP literal) are different cap hosts, so only the global cap bounds them together. Accepted, because both caps are small.
- If the owner raises `DEMO_MIN_CHECK_INTERVAL_SECONDS`, existing visitor services keep their interval until they are updated (an update must then meet the new minimum).

## 8. Single process and start command (spec 003d)

Demo mode keeps state that only works in one process (the reset schedule of 003c and the in-memory rate limits of 003b). So while demo mode is on, exactly one process per database runs it. **Design decision:** one process, enforced by a PostgreSQL lock taken by the start command before the server starts. The alternatives (several processes sharing state, leader election) are out of scope. The lock is taken outside the application because uvicorn only acts on a stop signal after application startup has finished, so a wait inside startup couldn't be stopped.

### The start command: `python -m app.serve`

The container and the docs start the API with this command (`app/serve.py`), in every mode. It reads the settings with the app's own rules (environment, then `.env`), runs the migrations in a child process (`python -m alembic upgrade head`, with the resolved `DATABASE_URL`, so Alembic's logging setup never reaches the server), then runs uvicorn in its own process on `0.0.0.0` and `PORT` (default 8000), without auto-reload.

| Step | Demo mode off | Demo mode on |
|---|---|---|
| 1 | load settings and `PORT` | load settings, check `WEB_CONCURRENCY` (unset or empty = 1; must be decimal digits ≥ 1; above 1 refuses), then `PORT` |
| 2 | — | validate every demo setting (003a, 003d, 003c and 003b), all errors at once |
| 3 | — | require PostgreSQL |
| 4 | — | start the waiting responder, then take the demo lock (below) |
| 5 | — | start the heartbeat |
| 6 | migrations (child process) | migrations (child process), only now that the lock is held |
| 7 | server: `workers` from `WEB_CONCURRENCY` (uvicorn reads it, as before), no reload | reset the stop-signal handlers, set the start marker, stop the waiting responder, server with 1 worker, no reload |

Until step 7, SIGTERM and SIGINT only ask the start command to stop: during the lock wait it exits 0 within about a second without migrating; during the migrations it ends the migration child and exits 0 (PostgreSQL rolls back an unfinished revision). From step 7 the server owns stop signals and acts on them once application startup has finished.

**Start marker:** the start command sets an in-memory flag in `app/core/runtime.py` just before starting the server. With demo mode on, application startup refuses without it, before any demo step: `Demo mode must be started with the project start command (python -m app.serve)`. Auto-reload, extra workers and other start commands (a platform override, `uvicorn app.main:app`) run the app in a process without the flag, so demo mode can't run under them. For development with auto-reload, keep demo mode off: `alembic upgrade head && uvicorn app.main:app --reload`.

**Messages and exit statuses** (all logged by `app.serve`):

| Situation | Message | Exit |
|---|---|---|
| Invalid settings | `Invalid settings:` plus one line per error (no values echoed) | 1 |
| Invalid `PORT` | `PORT: must be a whole number from 1 to 65535` | 1 |
| Invalid `WEB_CONCURRENCY` (demo on) | `WEB_CONCURRENCY: must be a whole number of at least 1` | 1 |
| `WEB_CONCURRENCY` above 1 (demo on) | `Demo mode requires a single process (WEB_CONCURRENCY=<n>)` | 1 |
| Invalid demo settings | `Invalid demo settings:` plus every error | 1 |
| Not PostgreSQL (demo on) | `Demo mode requires PostgreSQL` | 1 |
| Port can't be bound by the waiting responder | `Demo mode could not listen on port <port>: <reason>` | 1 |
| Wrong credentials, missing database, other permanent error | `Demo mode could not connect to the database: <reason>` (never the password), at once | 1 |
| Lock still held when the wait ends | `Demo mode requires a single process: another process holds the demo lock` | 1 |
| Database never reached during the wait | `Demo mode could not reach the database to take the demo lock` | 1 |
| Migrations failed | `Migrations failed (exit status <n>)` | 1 |
| Stop signal during the wait or the migrations | `Stop signal received; exiting` | 0 |
| Lock lost | `Demo lock lost (<reason>); stopping demo jobs and exiting` | 1, immediately |

### The demo lock

- **What:** a session-level PostgreSQL advisory lock (`pg_try_advisory_lock`), held on a dedicated autocommit connection that only the lock uses (not the pool used by requests and checks). PostgreSQL releases it when that connection ends: at once on a clean stop or a crash. No table, no migration.
- **Identity:** a signed 64-bit key from SHA-256 of the lock name (`DEMO_LOCK_NAME`) and the database name. Staging and production sharing one database must use different lock names, or the second refuses.
- **Taking it:** one attempt per second until `DEMO_LOCK_WAIT_SECONDS` ends (0 = one attempt). Each connect attempt has a 2-second timeout (libpq's minimum), and a stop signal abandons an attempt in progress. A database that refuses or times out is retried; a permanent error (wrong password, missing database) is refused at once.
- **Connection settings:** the lock connection uses `DATABASE_URL` and keeps its query parameters; its own options win (`connect_timeout=2`, `application_name=service-monitoring-api-demo-lock`, keepalive settings appended to any `options`).
- **Dead clients:** the lock connection asks PostgreSQL to probe it (`tcp_keepalives_idle` = K/3, `tcp_keepalives_interval` = K/9, at least 1 s, 3 probes, with K = `DEMO_LOCK_KEEPALIVE_SECONDS`), so the server releases the lock of a client lost to a network failure in under K. Over a Unix socket a network loss can't happen, and a dead process closes the socket.
- **Heartbeat:** every `DEMO_LOCK_HEARTBEAT_SECONDS`, a query of `pg_locks` on the lock connection confirms it still holds the key. A watchdog abandons the query after `DEMO_LOCK_TIMEOUT_SECONDS`, because a call on a dead network can block regardless of statement timeouts. On the first failure (an error, the timeout, or the lock gone) the process stops the demo jobs (with at most 1 s for them), logs the reason and ends immediately with status 1, without a graceful server shutdown (requests in progress are dropped), within the heartbeat timeout plus 2 seconds of the failed heartbeat's start. A running reset (003c) is rolled back by PostgreSQL. The platform restarts the process, which takes the lock again. A brief network blip therefore costs a restart.
- **Lock status:** `app.core.runtime.demo_lock_is_held()` runs a fresh query with the heartbeat timeout; anything but a confirmed "held" is false. 003c calls it just before committing a reset.

- **Silent clients behind a proxy (amendment 1, RF-6a):** the lock connection also sets `idle_session_timeout` to three heartbeat intervals (30 s with the defaults). Behind a connection proxy such as Neon's, the TCP probes above reach the proxy, not the client. Measured on Neon: a holder whose network vanished kept the lock for more than 21 minutes. With the setting, the lock was free about 23 s after the drop. A live holder is never idle that long, because the heartbeat queries every interval. This needs PostgreSQL 14 or later; an older server rejects the setting, which is refused at once as a permanent connection error.

### The waiting responder (amendment 1, RF-5a)

From step 4 until just before the server starts, a tiny standard-library HTTP server (`app/services/waiting_responder.py`, daemon threads) listens on the server's host and port:

| Request | Answer |
|---|---|
| `GET` or `HEAD /health` | 200 `{"status": "starting"}` |
| anything else | 503, `Retry-After: 5`, `{"detail": "Demo is starting. Retry in a few seconds."}` |

It reads no body, keeps no client state and logs nothing. It stops (freeing the port) just before uvicorn starts, and on every early exit. uvicorn binds the port only after the application's start-up, so there is a gap of a few seconds with no listener: about 4 s on Render's free instance, seen as 502 from the platform. **Why:** platforms such as Render start the new instance first and stop the old one only once the new one passes its health check. Without the responder, the new process waits for the lock without answering, so it never becomes healthy, the old one is never stopped, and every deploy fails after the lock wait. With it, the platform switches over and stops the old process, which releases the lock as it stops, and the new one takes over. Measured in compose: the waiting instance took the lock 1 s after the holder stopped.

**Known limit:** after the lock is lost, the old process may keep running for up to the heartbeat interval plus the heartbeat timeout plus 2 seconds (17 s with the defaults). During that window another process can already hold the lock. "Exactly one process" is guaranteed only outside that bounded window.

### Settings (read only while demo mode is on)

| Setting | Default | Valid values |
|---|---|---|
| `DEMO_LOCK_WAIT_SECONDS` | `60` | 0–3600 (0 = one attempt) |
| `DEMO_LOCK_HEARTBEAT_SECONDS` | `10` | 1–300 |
| `DEMO_LOCK_TIMEOUT_SECONDS` | `5` | 1–60, below the heartbeat interval (the error names both) |
| `DEMO_LOCK_KEEPALIVE_SECONDS` | `30` | 10–600 |
| `DEMO_LOCK_NAME` | `service-monitoring-api-demo` | 1–100 ASCII letters, digits, `-` and `_` |

Integers use decimal digits only. `WEB_CONCURRENCY` and `PORT` are the server's variables, read from the process environment only (not from `.env`), as before.

### Deployment

- **PostgreSQL directly.** A transaction-pooling proxy (for example PgBouncer in transaction mode) can't hold a session lock reliably. It is unsupported and not detected.
- **`WEB_CONCURRENCY` must be 1** in demo mode. Some platforms set it automatically; the start command refuses above 1.
- **Deploys:** a new process waits up to `DEMO_LOCK_WAIT_SECONDS` for the old one to stop, then refuses. Stop-first platforms work directly. Start-first platforms (they wait for the new instance to be healthy before stopping the old one) work through the waiting responder, provided they stop the old instance within the lock wait. Requests reaching the new instance meanwhile get 503 with `Retry-After`. With a restart policy, a refusal at startup becomes a restart loop slowed only by the platform's backoff.
- **PostgreSQL 14 or later** in demo mode (`idle_session_timeout`, RF-6a).
- **Container:** the image runs `CMD ["python", "-m", "app.serve"]` in exec form, so the start command is PID 1 and receives `docker stop` itself. The healthcheck start period is 180 s: the worst-case startup with default settings is the lock wait (60 s) + migrations (30 s allowance) + seed validation (one resolution timeout, 2 s) + 003c's write drain (5 s) + 003c's reset bound (under 60 s), about 157 s. It is a fixed value; raise it by hand if you raise those settings.

## 9. Periodic reset (spec 003c)

While demo mode is on, the API removes everything visitors created at fixed UTC slots, catches up after downtime, retries a failed reset, holds writes only briefly, and tells visitors on `GET /` when the next reset happens.

### Settings (read only while demo mode is on)

| Setting | Default | Valid values |
|---|---|---|
| `DEMO_RESET_INTERVAL_HOURS` | `24` | 1–168 |
| `DEMO_RESET_ANCHOR` | `00:00` | UTC time of day, exactly `HH:MM` (00–23, 00–59) |
| `DEMO_RESET_POLL_SECONDS` | `60` | 10–3600 |
| `DEMO_RESET_RETRY_MINUTES` | `10` | 1–1440 |
| `DEMO_RESET_MAX_SECONDS` | `30` | 1–600 |
| `DEMO_RESET_WRITE_WAIT_SECONDS` | `5` | 1–60 |
| `DEMO_RESET_MAX_WAITING_WRITES` | `10` | 1–100 |

Integers use decimal digits only; an invalid value stops startup, reported together with the other demo settings by the start command (§8).

### Slots and state

- **Slots** are every instant `A + k × I` in UTC, where `A` is the anchor time of day on 1970-01-01 and `I` the interval, for whole numbers `k`. With the defaults there is a slot every day at 00:00 UTC. An interval that doesn't divide 24 makes slot times drift across the day (5 h: 00:00, 05:00, …, 20:00, then 01:00 the next day). 168 h gives weekly slots on **Thursdays**, because 1970-01-01 was a Thursday.
- **Current slot**: the latest slot at or before now. **Due**: the stored last completed slot (`demo_state.last_completed_slot`, one row) is empty or earlier than the current slot.
- Everything uses the application's UTC clock with time-zone-aware values, never the database clock. The last completed slot and the reset state (idle, running, retry pending) are also kept in memory: loaded at startup, updated on every commit.
- **First start, re-enable:** on a database where no reset has completed, the slot is empty, so a reset runs at startup. When demo mode is turned on again after a gap, a reset runs at startup and removes visitor services left from before (they keep origin "visitor"). Switched off and on within the same slot, no reset is due: leftovers stay until the next slot.

### When a reset runs

A due check runs at startup, at each slot, at every poll interval, and when a retry delay ends; it starts a reset when one is due and none is running. At most one reset runs at a time. A slot or poll during a reset, or while a retry is pending, starts nothing. Once the retry time has passed, though, the next slot or poll does the retry itself, so a retry job lost to a paused machine (discarded as too late) or skipped while another trigger held the turn never stalls the resets. Several missed slots lead to a single reset.

The slot, poll and retry jobs run in their own scheduler (`app/workers/demo_jobs.py`), separate from the check jobs, so busy check workers never delay or skip them. A job running up to one poll interval late still runs, and several late runs collapse into one, so a slot missed while the machine was paused is caught at most one poll interval late.

### What a reset does

1. Fix the slot it serves as the current slot (a slot that passes during the reset causes one more reset afterwards).
2. Close the write gate, then wait for writes in progress to finish, up to `DEMO_RESET_WRITE_WAIT_SECONDS`. If they don't finish, the attempt fails.
3. In one transaction: delete every visitor service and, explicitly, its stored checks; re-apply the seed list to the seeded services (003a); store the slot as the last completed slot. Just before committing, confirm with a fresh query that this process still holds the demo lock (§8). Data changes and the slot are committed together or not at all. Seeded and ordinary services and their checks are kept. (A visitor service on a seed's URL is deleted with the rest; at startup, seeding runs first and adopts it with its history.)
4. Bring the schedules in line with the database: exactly one job per active service at its current interval, none for deleted or inactive services. Correct jobs are left alone, so their timers don't restart. Reconciliation and the schedule changes of create, update and delete requests take turns, and reconciliation reads the database only once it has its turn. Seeded services created, adopted or reactivated get an immediate first check.
5. Notify 003b (it clears its per-client attribution, §10), then open the gate.

**Bounds:** every statement of the reset transaction has a database-enforced timeout (`SET LOCAL statement_timeout`) and the session an idle-in-transaction timeout, both equal to `DEMO_RESET_MAX_SECONDS`, and the elapsed time is checked between statements. So a reset holds the database for **less than twice** the maximum duration, even if the process stalls. PostgreSQL 15 has no per-transaction timeout. Nothing else interrupts a reset, except 003d's exit on lock loss, which ends the connection and rolls the transaction back.

**Failure** (an error, a timeout, the write drain, the lock not confirmed): the database stays as it was, the failure is logged (`Demo reset for slot … failed (<reason>); retrying at …`), the schedules are reconciled and the gate opens (no 003b notification), and the reset is retried `DEMO_RESET_RETRY_MINUTES` after the failure was detected, again at that delay while a reset is still due. If reconciliation fails, the error is logged, the gate opens anyway, and reconciliation is retried at every poll.

**Clock moved back:** if the stored slot is later than now, it is replaced by the current slot, with a warning and without a reset. Visitor data from before the jump stays until the next slot.

**Shutdown during a reset:** a stop signal sets a flag (the server's own handler still runs), so writes waiting at the gate get 503 and are not processed. The process doesn't wait for the reset; PostgreSQL rolls back the uncommitted transaction, the slot isn't stored, and the next start catches up.

The reset at maximum size (20 visitor services with 288 checks each, 5 seeds with a week of history) took 0.05–0.08 s on the compose PostgreSQL (`python -m tools.reset_benchmark`).

### Writes during a reset

The write gate (`app/services/demo_gate.py`) is a pure ASGI middleware that runs before routing; spec 003b's rate check runs in front of it (§10), so a 429 is never held. While a reset runs, non-write requests are served normally. A write (POST, PUT, PATCH or DELETE, any path) waits on the event loop, without occupying a request worker, for up to `DEMO_RESET_WRITE_WAIT_SECONDS`; if the gate opens it is processed normally, with every check (404, 403, caps, duplicates) evaluated after the reset. If it doesn't, or if `DEMO_RESET_MAX_WAITING_WRITES` writes are already waiting:

```
503  Retry-After: <DEMO_RESET_WRITE_WAIT_SECONDS>
{"detail": "Demo reset in progress. Retry in a few seconds."}
```

The write isn't processed. A 503'd write still counts toward 003b's write limit, so retrying at once several times can lead to a 429. A read that overlaps a reset may see some data from before and some from after.

### The notice on `GET /`

While demo mode is on, `GET /` adds two fields, computed from memory only (it never queries the database, so it answers when the database is down):

- `demo_notice`: `Demo data resets every N hours.` (`every 1 hour.` when N is 1);
- `next_reset_at`: UTC, ISO 8601 to the second with `Z`, rounded up: the next slot when idle; the current time when a reset is due or running; the retry time when a retry is pending.

With demo mode off neither field is present. `GET /` has no response schema (spec 000), so the API schema document is unchanged.

### Browsers on `GET /` (spec 006)

`GET /` first asks `prefers_html()` (`app/services/negotiation.py`, a pure function) whether the request's `Accept` headers prefer `text/html` to `application/json`:
- Each type's quality comes from the most specific matching range (`text/html`, else `text/*`, else `*/*`; the same for `application/json`), and is 0 when nothing matches.
- Among equally specific duplicates, the highest quality wins. Malformed ranges are dropped.
- Several `Accept` headers are read together (`getlist`).

If HTML wins strictly, the answer is `307` with `Location: /docs`, the same `DOCS_PATH` as the JSON's `docs` field. Otherwise the JSON above is returned. Both carry `Vary: Accept`.

A tie (`*/*`, as curl and httpx send) gives the JSON, so `tools/live_checks smoke` and scripts are unaffected. `HEAD /` still answers 405, because FastAPI adds no HEAD to GET routes. The redirect counts toward the 003b rate limit like any request. `root()` has no docstring on purpose: FastAPI would publish it in the API schema document.

### Checks for deleted services (demo mode on and off)

A check that finishes after its service was deleted (by a reset or a delete request) stores nothing and logs a warning (`Service <id> no longer exists; check result not stored`). The check job re-checks that the service exists before storing; on PostgreSQL an insert racing with the delete waits for it and then fails its foreign key, which is treated the same way. PostgreSQL never reuses service ids. On SQLite (development and tests only) an id can be reused after a delete; accepted.

### Startup time

With the defaults: 003d's lock wait (60 s) + migrations + seed validation (one resolution timeout) + under twice the reset maximum (60 s). The write drain takes no time at startup, because no writes have been admitted. 003d's container healthcheck start period (180 s) is sized from this.

### Owner-approved exception to constitution principle 1

A reset deletes every visitor service together with all of its stored checks. This is a standing exception to principle 1 ("never … drop … a metric"), limited to demo mode, approved by the owner on 2026-11-23 (spec 003c). Seeded services' checks are never deleted, altered or fabricated, and ordinary services' checks are never touched by a reset. Not storing a check whose service was already deleted is not part of the exception: the check belongs to no existing service.

## 10. Rate limiting and client identification (spec 003b)

While demo mode is on, every client gets a request budget, with a smaller budget for writes, and its own cap on visitor services. While demo mode is off, nothing in this section applies (no limiter, no client identification, no per-client cap).

### Settings (read only while demo mode is on)

| Setting | Default | Valid values |
|---|---|---|
| `DEMO_RATE_GENERAL_LIMIT` | `60` | 1–1000 requests |
| `DEMO_RATE_GENERAL_WINDOW_SECONDS` | `60` | 1–3600 |
| `DEMO_RATE_WRITE_LIMIT` | `10` | 1–1000 requests |
| `DEMO_RATE_WRITE_WINDOW_SECONDS` | `60` | 1–3600 |
| `DEMO_PER_CLIENT_VISITOR_CAP` | `3` | 1 to `DEMO_GLOBAL_VISITOR_CAP` (the error names both variables) |
| `DEMO_TRUSTED_PROXY_HOPS` | `0` | 0–10 |
| `DEMO_MAX_FORWARDED_ENTRIES` | `100` | 10–1000 |
| `DEMO_IPV6_PREFIX_LENGTH` | `64` | 32–128 |
| `DEMO_RATE_MAX_CLIENTS` | `10000` | 100–100000 |

Integers use decimal digits only; invalid values stop startup, reported together with the other demo settings by the start command (§8).

### Which requests count

- **Liveness**: the exact path `/health`, any method, any query string. Never counted, so **platform health probes should use `/health`**. (`/health/` and `/Health` are counted.) `/health` touches neither the database nor the scheduler.
- **Write**: POST, PUT, PATCH or DELETE on any path (unknown paths too), by method alone. It counts toward both the general and the write limit.
- **Every other HTTP request counts toward the general limit**: `GET /`, the interactive docs and the API schema document, unknown paths, `HEAD` and `OPTIONS`. Opening the docs makes about 3 counted requests (the page, the schema and the browser's `/favicon.ico`).

### Limits and the 429

Both limits are **sliding windows** over accepted requests: a request accepted at time `t` counts while `now − t < W` (monotonic clock); one exactly `W` seconds old no longer counts. A request answered 429 counts toward nothing; an accepted request counts whatever happens next (any status, a disconnect, a 503 from the reset gate). For a write, both limits are evaluated, so the 429 names every exceeded one.

The check runs in the outermost middleware (`app/services/rate_middleware.py`), before routing, error handling and the reset's write gate (§9), so a 429 is never held by a reset and comes before every other response of §7:

```
429  Retry-After: <S>   content-type: application/json
{"detail": "Rate limit exceeded: general limit (60 requests per 60 s) and write limit (10 requests per 60 s). Retry after 12 seconds."}
```

`<S>` is the time until every exceeded limit would accept the request (`oldest + W − now` for each, rounded up, at least 1, the largest). Only the exceeded limits are listed, general first; `second` when S is 1. A `HEAD` request gets the same status and headers with no body. Long windows give long `Retry-After` values. Rate limiting never makes a request wait: each counted request is accepted or rejected at once.

If the limiter itself fails, the error is logged (class only, no address) and the request is processed uncounted (**fail open**), a deliberate trade of some protection for availability.

### Client identification

The client address is:
- **`DEMO_TRUSTED_PROXY_HOPS=0` (default)**: the connection address. `X-Forwarded-For` is ignored, so a forged header changes nothing.
- **`DEMO_TRUSTED_PROXY_HOPS=N`**: all `X-Forwarded-For` lines are joined, split by commas, trimmed, empty entries dropped, the last `DEMO_MAX_FORWARDED_ENTRIES` kept, and the **N-th entry from the right** taken (N = 1 is the one the nearest proxy added). Accepted entries: strict dotted-quad IPv4 (no leading zeros) with an optional `:port`, never bracketed; any RFC 4291 IPv6 text, optionally bracketed, with `:port` only when bracketed. Ports are 1–65535 without leading zeros. Zone IDs and anything else are invalid. A missing header, fewer than N entries or an invalid selected entry fall back to the connection address; an invalid entry logs `Ignored an invalid X-Forwarded-For entry; using the connection address` at most once a minute.

**Setting N for a deployment:** set it to the number of proxies in front of the app that append to `X-Forwarded-For` (typically 1 for a single platform load balancer), and make the app **reachable only through those proxies**, otherwise a client can forge its identity. Left at 0 behind a proxy, every visitor shares the proxy's address and one budget. A proxy that replaces the header instead of appending, with N set too high, makes everyone fall back to the proxy's address.

The address becomes a **client**: an IPv4 address is a client by itself; an IPv4-mapped IPv6 address (`::ffff:a.b.c.d`) is the IPv4 client; any other IPv6 address is grouped by its first `DEMO_IPV6_PREFIX_LENGTH` bits (NAT64, 6to4 and similar forms stay IPv6); a missing or non-IP connection address (for example a Unix socket) is the single client **`unknown`**, with one budget and one per-client cap. Behind a Unix socket with 0 hops, every request is `unknown`; use a TCP proxy with N hops instead. Locally, Docker Desktop or WSL port publishing can make every request come from the Docker gateway, so all local requests share one client.

### Server options in demo mode

The start command (§8) runs uvicorn with `proxy_headers=False`, so the server never rewrites the connection address from forwarding headers (the app does its own identification), and `access_log=False`, so client addresses are not written to the server log. Demo mode runs only through that command (start marker, §8). With demo mode off the server options are as before.

### Per-client visitor-service cap

A create from a client that already has `DEMO_PER_CLIENT_VISITOR_CAP` attributed visitor services gets `409 {"detail": "Demo limit reached: at most <C> visitor services per client."}`, checked in the §7 order (global cap → per-client cap → per-host cap), before the hostname lookup, and again in the atomic store step. That step now always takes a process-wide lock (plus the PostgreSQL advisory lock), so the cap re-checks, the store, the commit and recording the attribution happen as one serialized step; deletes remove attribution inside the same kind of step, so a create never sees a stale count. A committed reset clears all attribution (§9). Failed requests or resets change no attribution, and updates never do. Another client may delete a visitor service (no accounts); the creator's count drops when the delete commits. A deactivated visitor service still counts until deleted or reset.

### State, memory and privacy

Counters and attribution live **in memory, in the single demo process** (§8), and are lost on restart. After a restart, visitor services that survived count only toward the global and per-host caps until deleted or reset, so a client may hold more than the per-client cap until the next reset. If the owner changes `DEMO_TRUSTED_PROXY_HOPS` or `DEMO_IPV6_PREFIX_LENGTH`, attribution recorded under the old keys stays until those services are deleted or reset.

For each client and limit, at most L timestamps are kept (L = that limit), so memory is at most `DEMO_RATE_MAX_CLIENTS × (general limit + write limit)` timestamps plus attribution. With the maximum settings that is about 2×10^8 timestamps, several gigabytes; with the defaults, 10,000 clients with full windows used 34.9 MB (`python -m tools.rate_benchmark`). Counters of a client are dropped once its windows hold no requests, by a light sweep every general window (failures are logged and never affect requests). When a new client would exceed `DEMO_RATE_MAX_CLIENTS`, the counters of the client tracked longest without a request are dropped first; an evicted client starts a fresh window and may pass sooner than its `Retry-After` said. Attribution is never evicted (the global cap bounds it). The limit check added 8–9 µs per request at the 95th percentile in the benchmark.

Client addresses are never stored in the database or written to the application's logs.

## 11. Public demo deployment (spec 004)

The public demo runs on free tiers: a Render web service running the project image, with a Neon PostgreSQL 15 database. The maintainer procedures are in [`deployment.md`](deployment.md).

```mermaid
flowchart LR
    M[merge to master] --> CI[CI: lint, format, typecheck, test, migrations]
    CI -- success, push, still the head --> G[deploy.yml gate]
    G --> B[build and push ghcr.io image :sha]
    B --> R[Render deploy of :sha]
    R --> N[new instance: waiting responder answers /health]
    N -- Render stops the old instance, lock released --> T[new instance takes the lock, migrates, serves]
```

- **Gate (`tools/deploy_rules.py`, `tools/render_deploy.py`):** an automatic deploy needs all of the following: a CI run triggered by a push to `master` in this repository, a successful conclusion, and the commit still being the `master` head. A late green re-run of an older commit never deploys. Manual runs are for the owner only, with a passing commit. A rollback is refused if the failing commit adds a migration file.
- **Start-first handover:** Render starts the new instance before stopping the old one and has no stop-first option (measured in spec 004 T1). The new process answers `/health` while it waits for the demo lock (§8, waiting responder), so Render switches over and stops the old one. Requests reaching the new one meanwhile get 503 with `Retry-After`. A new version that can't start never takes over: Render keeps the old instance.
- **Client identification:** Render delivers `X-Forwarded-For` as `client, Cloudflare edge, Render internal proxy`, so `DEMO_TRUSTED_PROXY_HOPS=3` (§10).
- **Database connection:** the direct Neon endpoint (the session lock needs a real session), with `sslmode=verify-full`, `sslrootcert=/etc/ssl/certs/ca-certificates.crt` and `channel_binding=require` in `DATABASE_URL`. The client library bundled with `psycopg2-binary` can't find system CAs through `sslrootcert=system`. TLS ends at Neon's proxy, so the database itself reports a non-TLS session.
- **Sleeping:** Render stops the instance after 15 minutes without requests. The next request starts it (measured 13 s for the platform, plus about 23 s of app start-up at 0.1 CPU). Checks and resets don't run while asleep, so status and uptime figures cover only the time the demo was awake, and a missed reset runs at wake (003c).

## 12. Known trade-offs

- **Tests run on SQLite** (in memory) with the scheduler mocked; production runs on PostgreSQL. The default suite builds tables from the models, so it cannot see differences between the migration history and the models. That gap is closed by the `migrations` CI job: `python -m tools.schema_check` compares a database built by `alembic upgrade head` with one built from the models, and `pytest -m postgres` exercises the migrations, the metrics/status endpoints and the demo caps and duplicate detection under concurrency on PostgreSQL. Other Postgres-specific behavior in the rest of the suite is still not covered (roadmap spec 008).
- **Sync SQLAlchemy sessions** in both requests and scheduler threads: simpler than mixing async and threaded code, at the cost of one blocking DB call per operation.
- **Status aggregation queries per service** (latest metric, recent failures, average, 24h window), which is fine for the expected number of services.
- **Name resolution with abandoned threads**: each lookup runs `getaddrinfo` in a daemon thread with a deadline. A lookup that outlives the deadline keeps its thread until the system resolver gives up; its result is discarded. This honors every name source the OS uses (hosts file, container DNS) without a new dependency.
- **The default test suite is offline**: an autouse guard blocks DNS and non-loopback connections, and a fake resolver answers every hostname with a public address unless a test says otherwise.
- **Public demo on free tiers (spec 004):**
  - it sleeps when idle, so check history has gaps and the first request after sleeping is slow;
  - each deploy costs about one start-up of 503s during the handover;
  - there are no backups and no monitoring;
  - a seed removed from the list can't be retired while demo mode is on (a known gap; the stop-gap is pausing the demo);
  - the trusted proxy hop count (3 on Render) is a measured fact about the platform. If Render changes its proxy chain, it must be re-measured (`docs/deployment.md` §10).
- **Metrics retention (spec 005)** deletes checks by age only, so figures cover the retention period, and a service whose checks have all expired is missing from the status until its next check. The status query still averages every stored check of each service, which dominates its cost on large tables (measured p95 844 ms at 1.1 M rows before cleanup). Retention bounds that cost, but doesn't change the query.

## 13. Metrics retention (spec 005)

**What:** checks older than `METRICS_RETENTION_DAYS` are deleted automatically, in batches, by a thread of its own. The constitution lists this as an approved exception to principle 1.

| Setting | Default | Allowed values |
|---|---|---|
| `METRICS_RETENTION_DAYS` | 30 | whole number, `FAIL_THRESHOLD` + 1 to 3650 |
| `METRICS_CLEANUP_INTERVAL_MINUTES` | 60 | whole number, 5 to 1440: from the end of a run to the next, and a run's time budget |
| `METRICS_CLEANUP_BATCH_SIZE` | 1000 | whole number, 100 to 100000 |
| `METRICS_CLEANUP_BATCH_PAUSE_SECONDS` | 0.1 | decimal, 0 to 10 |
| `METRICS_CLEANUP_STATEMENT_TIMEOUT_SECONDS` | 30 | whole number, 1 to 300 (PostgreSQL only) |

- **The minimum retention:** a check interval is at most one day. With `FAIL_THRESHOLD` + 1 days, every active service therefore keeps at least `FAIL_THRESHOLD` checks, so UP/DOWN (§4) never runs short of data.

**Worker** (`app/workers/retention_worker.py`):
- It is a daemon thread named `metrics-cleanup`, started as the lifespan's last step in both modes. It doesn't use the check scheduler's or the demo scheduler's workers.
- It runs once at startup, then waits one interval after each run ends (fixed delay), so runs in one process never overlap.
- **Stop sources:** its own event (lifespan shutdown), `runtime.stopping` (the stop signal; `wrap_stop_signals` is now installed in both modes), and the demo lock's lost callback.
- A stop never waits for the thread, and a daemon thread never keeps the process alive.

**One run** (`app/services/retention.py`, rules in `retention_rules.py`):
1. It opens one pooled connection for the whole run. On PostgreSQL it takes `pg_try_advisory_lock(lock_key("metrics-cleanup", <database>))` on that session. If another process holds it, the run logs `Metrics cleanup skipped: another process is running one` and ends. The lock ends with the session, so a dead process never blocks later runs. It needs a direct (non-pooled) endpoint.
2. The cutoff is the application's UTC time minus the period, fixed for the run. The run logs `Metrics cleanup started: cutoff=…` before deleting anything.
3. Batches follow, until a batch deletes fewer than the batch size:
   - each one is `DELETE … WHERE id IN (SELECT id … WHERE checked_at < :cutoff ORDER BY checked_at LIMIT :n FOR UPDATE SKIP LOCKED)` in its own transaction, with `SET LOCAL statement_timeout` on PostgreSQL;
   - it uses the existing `checked_at` index (about 8 ms per 1,000 rows measured);
   - `SKIP LOCKED` means a batch never waits for rows that a service deletion or a demo reset holds, so it can't deadlock with them. Those rows go at the next run.
4. Between batches:
   - the run checks the stop sources and its time budget (one interval);
   - it waits while a demo reset holds `batch_turn`;
   - after a full batch, it pauses.
5. The end line is `Metrics cleanup <completed|stopped early|stopped|failed>: deleted=<n> cutoff=<UTC> duration=<s>s`, with ` error=<type>` at WARNING for a failure. The error's message is never logged, because it can contain a host or a connection string.

**The demo reset** (§9) takes `batch_turn` before closing the write gate and holds it until it ends. A batch in progress delays the reset by at most one batch, which the statement timeout bounds, and this wait comes before the reset's own time limit. With no cleanup running, the reset is unchanged.

**Measured** (plan §0, a local PostgreSQL 15 with 1 M expired and 100 k retained checks across 10 services):
- defaults delete 1 M checks in 114 s;
- status p95 is 737 ms during the cleanup, against 844 ms before;
- checks stay on schedule.

**Limits:**
- The cutoff follows the application's clock and check times the database's, so the period is exact only up to their difference.
- Deleted rows free space for reuse, but the database file may not shrink.
- On SQLite (tests and local development) there is no cross-process lock and no statement timeout.

