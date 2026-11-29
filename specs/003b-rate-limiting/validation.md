# Validation - 003b Demo mode: rate limiting and client identification

**Verdict: SPEC FULFILLED** (re-validation 2026-11-29 on `4df592f`; CI run 46206009214 green on PR #11).

Local evidence was collected on 2026-11-28 on WSL2, with Python 3.11, Docker and PostgreSQL 15.19. `/sdd-validate` re-runs everything rather than trusting this file.

Branch: `feature/003b-rate-limiting`.

Commits:

| Task | Commit |
|---|---|
| Plan | `0d9188a` |
| T1 | `5324db7` |
| T2 | `e7d127c` |
| T3 | `4e37d9f` |
| T4 | `2940ef4` |
| T5 | `1107714` |
| T6 | `711a7ee` |
| T7 | `7942640` |
| T8 | `7e9a1f3` |
| T9 | this commit |

## Completion criteria

| Criterion | Result | Evidence |
|---|---|---|
| With demo mode on, a client over either limit gets 429 with the correct `Retry-After` and message, and gets through once the window allows, in automated tests (injectable clock) and in a manual run against the running stack | PASS | See "Evidence for the first criterion" below |
| Client identification behaves as RF-8 with 0 and N hops, including a forged header and every parsing case in RNF-8 | PASS | `test_rate_rules.py` covers entry parsing (valid and invalid cases, including leading zeros, ports `0` and `08080`, an empty port, bracketed IPv4, zone IDs, non-ASCII digits and nine groups), selection (lines, spaces, empty entries, more than M, Nth from the right, short header, invalid entry) and client keys. `TestClients` in `test_rate_middleware.py` covers 0 hops ignoring a forged header, N = 2, fallback with a warning at most once a minute, the zone, IPv4-mapped, IPv6 /64 grouping and `unknown`. Compose: with 0 hops, forged `X-Forwarded-For` values were ignored; with 1 hop, `198.51.100.1` was limited after 20 requests while `198.51.100.2` from the same container got 200 |
| The per-client cap returns its 409 in the 003a RF-16 order and is released on delete and after a committed reset | PASS | `TestPerClientCap` covers the boundary, other clients, global first, per-client before per-host, the re-check in the atomic step and no client key. `TestAttributionChanges` covers recording only on a committed create, removal on a delete (even by another client), a failed delete, updates and the route path. `TestAttributionOnReset` covers a committed reset clearing attribution and a failed one keeping it. PostgreSQL: `test_concurrent_creates_from_one_client_never_exceed_the_per_client_cap`, mutation-checked: without the process lock in `cap_guard` it fails. Compose: two creates got 201, the third got 409 `Demo limit reached: at most 2 visitor services per client.`, then a delete got 204 and a create got 201 |
| With demo mode on, the server runs with forwarding-header handling disabled and access logging disabled (through 003d's start command) | PASS | `test_serve.py::test_steps_in_order_with_demo_options` asserts `proxy_headers False` and `access_log False`, while demo-off options are unchanged. Compose: no uvicorn request lines in the container log, and no client address logged |
| With demo mode off, all existing tests pass unchanged and the API schema document is identical | PASS | The full suite passes (983 tests), and the OpenAPI snapshot test passes. The create route gained a `Request` parameter, which doesn't change the schema |
| The RNF-5 benchmarks are measured and recorded. The docs are updated per RF-15. The quality gates are green in CI | PASS | `python -m tools.rate_benchmark` (two runs): the limit check took 8.3 µs and 8.5 µs per request at the 95th percentile (target under 1 ms); 10,000 clients with full default windows used 34.9 MB (target under 50 MB); after the windows passed and a sweep, 0 clients were tracked. Docs: `docs/architecture.md` §10 (pointers from §7, §8 and §9; trade-offs moved to §11), `docs/SPEC.md`, the README "Rate limits" section with the updated demo note, and `.env.example`. Local checks: listed below. CI run 46203196646 on PR #11 is green |

### Evidence for the first criterion

**Automated:**
- `tests/test_rate_limiter.py::TestLimits` checks each limit at W − ε, W and W + ε, that a 429 counts nothing, that a write rejected by the general limit doesn't count as a write, both limits reported, and `Retry-After` taken from the oldest request.
- `tests/test_rate_middleware.py::Test429` checks the exact body, `Retry-After: 45`, the `HEAD` 429 with no body, the write-limit message, and passing again after the window.

**Compose run** (requests from a container on the compose network, with the general limit set to 20 per 30 s):
- 20 requests got 200, and the 21st got 429 `Retry-After: 30` with `{"detail":"Rate limit exceeded: general limit (20 requests per 30 s). Retry after 30 seconds."}`.
- `HEAD` got 429 with `Retry-After: 30` and no body.
- After sleeping the 30 s, the client got 200 again.
- Another container was not affected and got 200.

## Requirements

| Req | Result | Evidence |
|---|---|---|
| RF-1 | PASS | `TestRateSettings`: defaults, ranges, strict integers, per-client > global naming both, the range only without a valid global cap, combined errors. 003d's start command reports them (`test_every_invalid_demo_setting_at_once` via `validate_demo_settings`) |
| RF-2 | PASS | `test_serve.py`, compose |
| RF-3 | PASS | Relies on 003d's start marker (existing tests, unchanged) |
| RF-4 | PASS | `TestLimits`, `Test429`, `TestClassification` |
| RF-5 | PASS | `test_a_rejected_request_counts_nothing`, `test_a_write_rejected_by_the_general_limit_doesnt_count_as_a_write` |
| RF-6 | PASS | `TestRetryAfter`, `TestMessage`, `Test429` (`HEAD` included) |
| RF-7 | PASS | `test_a_429_is_answered_at_once_during_a_reset` (the gate's waiter must not be called), `test_before_404_and_422_of_the_real_app`, `test_the_app_installs_it_outermost` |
| RF-8 | PASS | Second completion criterion |
| RF-9 | PASS | Third completion criterion |
| RF-10 | PASS | `TestAttributionChanges`, `TestAttributionOnReset` |
| RF-11 | PASS | `TestMemory`: bounded deques, eviction of the longest-idle client, recency refreshed by rejected requests too, and the sweep. `test_demo_jobs.py`: sweep job at the general window, and a failing sweep logged. Attribution is never evicted (separate store) |
| RF-12 | PASS | `_assert_no_addresses` in the warning and fail-open tests; the access log is off; there is no schema change |
| RF-13 | PASS | `test_a_limiter_error_is_logged_and_the_request_processed_uncounted`: the ERROR log has the class only and no traceback, the requests are processed, and nothing is counted |
| RF-14 | PASS | `TestDemoModeOff` (30 writes all processed), `test_demo_mode_off_has_no_per_client_cap`, `test_demo_mode_off_starts_no_demo_machinery` (no limiter, no attribution) |
| RF-15 | PASS | Docs listed above |
| RNF-1 | PASS | The existing suite and the OpenAPI snapshot |
| RNF-2 | PASS | `check` does in-memory work under its own lock and never awaits; the per-client step uses a separate lock |
| RNF-3 | PASS | `test_many_threads_never_over_admit`, the attribution concurrency test, and the PostgreSQL per-client race |
| RNF-4 | PASS | `rate_rules` is pure and its tests were written first (76 tests); the injected clock is used throughout |
| RNF-5 | PASS | Benchmark above |
| RNF-6 | PASS | Options are set in `app/serve.py`'s `demo_server_options` (003d's single place) |
| RNF-7 | PASS | CI run 46203196646 on PR #11: all five checks pass (lint, format, typecheck, test, migrations). Local: `ruff check .` is clean and `ruff format --check .` reports 131 files formatted. `mypy` finds no issues in 85 files. `pytest`: 983 passed, coverage at or above the floor. `pytest -m postgres --no-cov`: 42 passed |
| RNF-8 | PASS | Each listed item maps to the tests above |

## Notes

**Why the process lock matters on PostgreSQL.** The advisory lock is released at the commit, which comes before the attribution is recorded. So the process lock in `cap_guard` is what keeps another create from re-checking in that window. The concurrency test widens the window by slowing `record`; without the process lock it fails.

**Logging in the fail-open path** (RF-12). It logs only the exception class, without a traceback, because an address-parsing error text could contain the client address.

**How the manual run was set up.** Requests came from short-lived containers on the compose network, each with its own address, so the WSL and Docker Desktop gateway didn't merge them into one client (spec edge case). The run used a throwaway database `check_rate`, dropped afterwards, and a scratch compose override that was not committed.

## First `/sdd-validate` (2026-11-29)

Verdict: NOT FULFILLED, on the quality gate only. Every RF and RNF passed. Findings:

1. **Fixed (blocking).** `tests/test_demo_jobs.py::test_job_configuration` (from 003c) expected the next slot at a fixed date, 2026-11-29 00:00 UTC. APScheduler computes `next_run_time` against the real clock, so the test failed once that date passed. It now uses the real clock and expects the next midnight.
2. **Fixed.** When the limiter check raised, the client key was not passed on, so a create skipped the per-client cap (RF-13 excludes that cap from fail-open). The key is now set before the check; `TestFailOpen` asserts it is still passed on (the assertion failed before the fix).
3. **Accepted.** `create_service` reads `service.id` after the commit, which can refresh it with a query inside the locked step. If that query failed, the service would be saved but not attributed. The window is very small, and the spec forbids only network lookups there.
4. **Accepted.** The lifespan loads the rate settings after seeding. Unreachable in practice: the start command validates every demo setting first, and the start marker blocks any other way to start.
5. **Accepted.** The benchmark measures Python allocations (`tracemalloc`), not the process's memory, and times client resolution plus the check, not the whole middleware. Both results are far below their targets.
6. **Accepted.** `str.strip()` trims all Unicode whitespace where the spec says "trim spaces". No practical effect.
7. **Accepted.** No test for a delete racing a create; both take the same locks in `cap_guard`, so it is covered by design and indirectly by the concurrency tests.

After the fixes: `ruff check .` and `ruff format --check .` clean (132 files), `mypy` no issues in 85 files, `pytest` 983 passed at 98.01%, `pytest -m postgres --no-cov` 42 passed, `python -m tools.schema_check` no differences.

## Re-validation (2026-11-29)

Verdict: SPEC FULFILLED, on `4df592f`. The reviewer confirmed both fixes (the only `app/` change is the client key moving before the check, and the new `TestFailOpen` assertion fails without it), re-ran every check (983 passed at 98.01%, 42 PostgreSQL tests, schema check clean, CI run 46206009214 green), found no other test comparing a real scheduler time with a fixed date, and agreed findings 3 to 7 are non-blocking. No new findings. The manual Compose run was not repeated; nothing it covers changed.
