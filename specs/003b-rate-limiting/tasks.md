# 003b - Demo mode: rate limiting and client identification — tasks

Status: draft (awaiting approval)
Spec: `spec.md` (approved) · Plan: `plan.md` (approved 2026-11-28)

Rules for every task:
- Implement one task, then stop.
- Logic is written test first (red, then green).
- After each task, run `ruff check --fix`, then `ruff check .`, `ruff format --check .`, `mypy` and `pytest` (coverage ≥ 88), chained with `set -o pipefail`.
- When a task touches the cap step or PostgreSQL behaviour, also run `pytest -m postgres --no-cov` (with `docker compose up -d db` and `TEST_POSTGRES_URL`).
- Time uses an injected monotonic clock, never real waiting (RNF-4). Client addresses are injected (RNF-8).
- Commit each task with `Refs: specs/003b-rate-limiting Tn`.

## Tasks

- [ ] **T1. Rate settings and server options.**
  - Add the nine settings, `RateConfig` and `load_rate_config(global_cap)` to `app/core/demo_settings.py`, and extend `validate_demo_settings` (plan §4.1).
  - Add `proxy_headers=False` and `access_log=False` to `demo_server_options`.
  - Add the commented settings to `.env.example`.
  - Tests first in `tests/test_demo_settings.py` and `tests/test_serve.py`.

  RF-1, RF-2
  - Done when the tests show:
    - the defaults, each range and strict integers;
    - a per-client cap above the global cap names both variables;
    - 003a, 003d, 003c and 003b errors reported together, and the 003b settings ignored while demo mode is off;
    - demo-mode server options include both new options, and demo-off options are unchanged.

    The `.env.example` test passes, and all quality checks are green.

- [ ] **T2. Pure rules, test first.** Write `tests/test_rate_rules.py` first, then `app/services/rate_rules.py` (plan §6): `classify`, `strip_zone`, `parse_forwarded_entry`, `select_forwarded`, `client_key`, `prune`, `retry_after`, `exceeded_message`. RF-4, RF-6, RF-8, RNF-4
  - Done when the tests failed first and pass after, covering:
    - **Classification:** `/health` with any method, `/health/`, `/Health`, `/health` with a query string, docs, unknown paths, `HEAD`, `OPTIONS`, and each write method.
    - **Entry parsing:** IPv4 with and without a port, bracketed IPv4 (invalid), IPv6 bare and bracketed with and without a port, an unbracketed IPv6 with a port (invalid), an embedded dotted quad, uppercase hex, leading zeros, ports `0`, `08080`, `65536` and an empty port, a zone ID, and garbage.
    - **Selection:** several lines, spaces, empty entries, more than M entries, the Nth from the right, a short header, an invalid selected entry.
    - **Client keys:** IPv4, IPv4-mapped, IPv6 grouping at 64 and another prefix, a zone stripped, and `unknown` for `None` or `testclient`.
    - **Windows:** `prune` at W − ε, W and W + ε.
    - **`retry_after`:** rounding up, and a minimum of 1.
    - **The message:** for one limit, both limits and S = 1.

    All quality checks are green.

- [ ] **T3. The rate limiter.** Write `tests/test_rate_limiter.py` first, then `app/services/rate_limiter.py` (plan §4.3, §7.2). RF-4, RF-5, RF-11, RNF-2, RNF-3
  - Done when the tests show, with an injected clock:
    - Each limit at its boundaries.
    - A 429 counts nothing, and a write rejected by the general limit doesn't count toward the write limit.
    - Both exceeded limits are reported, with the right `Retry-After`.
    - The deques are bounded by L.
    - At the maximum, eviction drops the client longest without a request, and any request refreshes recency.
    - `sweep` empties an idle limiter, and lazy pruning drops empty clients.
    - Concurrent `check` calls from many threads never over-admit.

    All quality checks are green.

- [ ] **T4. The middleware.** Write `tests/test_rate_middleware.py` first, then `app/services/rate_middleware.py` (plan §7.1, §7.4). Register it in `app/main.py` after the write gate. RF-4, RF-6, RF-7, RF-8, RF-12, RF-13, RF-14
  - Done when the tests show, with injected client addresses and clock:
    - The exact 429 body and `Retry-After`, and a `HEAD` 429 with no body.
    - Liveness is never counted, and docs, unknown paths and `OPTIONS` are counted.
    - Precedence: a 429 is answered while the write gate is closed, and before 404/403/409/422; a limited write never reaches the gate.
    - Client resolution: 0 hops ignores a forged header; N hops uses the Nth entry; an invalid entry falls back and warns at most once a minute; zone, IPv4-mapped, IPv6 grouping and `unknown` handled.
    - The client key is placed in the request state.
    - Fail-open: an error is logged, the request is processed and nothing is counted.
    - No log record contains a client address.
    - Demo mode off: nothing is limited.
    - The OpenAPI snapshot is unchanged.

    All quality checks are green.

- [ ] **T5. Attribution store.** Write `tests/test_demo_attribution.py` first, then `app/services/demo_attribution.py` (`count`, `record`, `remove`, `clear`; plan §4.3). RF-10, RF-11
  - Done when the tests show:
    - `record`, `count`, `remove` (including an unknown id) and `clear` behave as specified;
    - counts per client are correct after mixed operations;
    - concurrent `record`/`remove` keep exact counts.

    All quality checks are green.

- [ ] **T6. Per-client cap in the write flows.**
  - In `app/services/service_writes.py` (plan §7.3):
    - add the per-client check between the global and per-host caps, both first and in the atomic re-check;
    - record attribution after the commit inside the step;
    - make `cap_guard` take the process lock (plus the advisory lock on PostgreSQL);
    - in demo mode, commit deletes inside the step and remove their attribution there.
  - In `app/api/v1/services.py`, the create route passes the client key from the request state.
  - Tests first in `tests/test_demo_writes.py` and `tests/test_demo_attribution.py`.

  RF-9, RF-10
  - Done when the tests show:
    - the exact per-client 409, and the order global → per-client → per-host;
    - at and above the boundary, another client still allowed;
    - attribution recorded only on a committed create (not on 409, 422 or a database error);
    - attribution removed on a committed delete, including by another client;
    - updates leave attribution unchanged;
    - demo mode off: no per-client check.

    The existing 003a tests pass, and all quality checks are green.

- [ ] **T7. Wiring: lifespan, reset hook and sweep job.** In `app/main.py`'s lifespan (plan §2.7):
  - build the limiter and the attribution store, and publish them;
  - register `attribution.clear` on the coordinator's `on_committed`;
  - add `add_sweep_job` to `app/workers/demo_jobs.py`;
  - clear the globals at shutdown.

  Tests in `tests/test_demo_startup.py`, `tests/test_demo_jobs.py` and `tests/test_demo_reset.py`. RF-10, RF-11, RF-14
  - Done when the tests show:
    - the lifespan wiring in demo mode, and none with demo mode off;
    - a committed reset clears attribution, and a failed reset doesn't;
    - the sweep job is configured at the general window, and a failing sweep is logged without affecting requests.

    All quality checks are green.

- [ ] **T8. PostgreSQL concurrency and the benchmark.**
  - Extend `tests/postgres/test_demo_concurrency.py` with concurrent creates from one client (plan §10).
  - Add `tools/rate_benchmark.py` (plan D9).

  RF-9, RNF-3, RNF-5
  - Done when:
    - `pytest -m postgres --no-cov` passes, with the new test mutation-checked: without the process lock in `cap_guard`, it fails;
    - `python -m tools.rate_benchmark` reports the p95 per-request time (target under 1 ms), memory growth for 10,000 clients (target under 50 MB), and the limiter empty after the windows. The results are recorded for T9;
    - the default suite and the quality checks are green.

- [ ] **T9. Docs, manual run, validation.** Update:
  - `docs/architecture.md`: new §10 "Rate limiting and client identification (spec 003b)", pointers from §7, §8 and §9, and the trade-offs moved to §11;
  - `docs/SPEC.md`: a scope line;
  - `README.md`: a "Rate limits" summary with the settings, the proxy setup and health probes, and an updated deployment note;
  - `specs/003b-rate-limiting/validation.md`: the evidence;
  - a manual compose run with demo mode on: requests from a container on the compose network, and with `DEMO_TRUSTED_PROXY_HOPS=1` plus `X-Forwarded-For`. It shows a 429 with `Retry-After` and passing again after the window, separate budgets per client, a forged header ignored with 0 hops, and the per-client 409 released on delete.

  RF-15, RNF-1, RNF-7
  - Done when:
    - the docs match the code (settings, classification, the 429, identification and proxy setup, `/health` for probes, `unknown`, the per-client cap and its restart exception, the memory bound and eviction, the in-memory single-process state);
    - the OpenAPI snapshot is green;
    - CI is green on a PR (pushed with the owner's confirmation).

## Coverage check

| Req | Tasks |
|---|---|
| RF-1 | T1 |
| RF-2 | T1 |
| RF-3 | relies on 003d's marker (no task; checked in T9 docs) |
| RF-4 | T2, T3, T4 |
| RF-5 | T3 |
| RF-6 | T2, T4 |
| RF-7 | T4 |
| RF-8 | T2, T4 |
| RF-9 | T6, T8 |
| RF-10 | T5, T6, T7 |
| RF-11 | T3, T5, T7 |
| RF-12 | T1 (access log), T4 |
| RF-13 | T4 |
| RF-14 | T4, T6, T7 |
| RF-15 | T1 (`.env.example`), T9 |
| RNF-1 | T4, T9 (OpenAPI snapshot, unchanged suite) |
| RNF-2, RNF-3 | T3, T8 |
| RNF-4 | T2, T3 |
| RNF-5 | T8, T9 |
| RNF-6 | T1 |
| RNF-7 | every task |
| RNF-8 | T1 to T8, item by item as in plan §10 |
