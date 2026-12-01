# Validation - 005 Metrics retention

**Verdict: PASS** (2026-12-01, after re-validation). The first `/sdd-validate` found one blocking defect. It was fixed in `d6018f1` (PR #19, CI green) together with four non-blocking findings. The re-validation confirmed all seven findings resolved, found no new blocking issue, and re-ran every check: `pytest` 1184 passed, `pytest -m postgres` 73 passed, `schema_check` clean.

Branch `feature/005-metrics-retention`. Implementation commits:

| Commit | Change |
|---|---|
| `223e631` | rules (T1) |
| `8551f93` | settings (T2) |
| `409f499` | cleanup run (T3) |
| `13b1780` | PostgreSQL tests (T4) |
| `c362352` | worker (T5) |
| `91fb9dc` | wiring (T6) |
| `b799c79` | docs (T7) |
| `10b8e90` | bench tool (T8) |

## Local checks (2026-11-30)

| Check | Result |
|---|---|
| `ruff check .`, `ruff format --check .`, `mypy` | clean (103 source files) |
| `pytest` | 1179 passed, coverage 97.5% (floor 88) |
| `pytest -m postgres --no-cov` (local compose PostgreSQL 15) | 71 passed |
| `python -m tools.schema_check` | no differences (no migration in this spec) |
| OpenAPI snapshot test (RF-14) | unchanged, passes in the default suite |

## Completion criteria

| # | Criterion | Result | Evidence |
|---|---|---|---|
| 1 | Settings and the refusal message | PASS | `tests/test_retention_settings.py` (36 tests). Covers the defaults, each bound, digits only (`"30.0"`, `" 30"`, `"+30"`, `"3_0"` refused), the pause refusing `nan` and `inf`, and the retention below `FAIL_THRESHOLD` + 1 refused with both settings named. A `FAIL_THRESHOLD` of 30 needs 31 days. Through `serve.main`, `Invalid settings:` is logged with one line per error and exit 1. The tests were written right after the code, and before the commit they failed against the old config (35 of 36). |
| 2 | Exactly the expired checks, on SQLite and PostgreSQL | PASS | `tests/test_retention.py::TestDeletion`: every kind of service (active, paused, seeded, visitor), newer checks and services kept. `tests/postgres/test_retention.py::test_the_cutoff_is_exact_to_the_microsecond`: cutoff − 1 µs deleted, cutoff and cutoff + 1 µs kept. |
| 3 | Run lifecycle | PASS | Start-up run in the background: `test_start_returns_at_once_and_runs_on_a_daemon_thread`. Fixed delay: `test_fixed_delay_after_each_run`. Skip while another process runs: `TestClaim` on PostgreSQL. Checks on time while a cleanup is blocked: `test_scheduled_checks_keep_running_while_a_cleanup_is_blocked`. Time budget: `test_budget_gives_stopped_early`. Stop before a batch and during a pause, and each stop source: `TestEndings` and the worker stop tests. Lock-loss callback: `test_lock_is_published_and_demo_jobs_stop_on_loss`. Reset turn, both ways: `TestResetTurn` and `test_demo_reset.py::TestRetentionBatchTurn`. Failures, including a statement timeout on PostgreSQL, logged with the type only: `test_failure_logs_the_error_type_and_never_its_message` and `test_statement_timeout_fails_the_run_with_the_error_type`. |
| 4 | Start and end lines | PASS | `tests/test_retention_rules.py::TestLines` (exact text for each outcome, zero deleted, error type), `test_start_line_comes_before_the_first_delete`, `test_nothing_expired_is_one_delete_and_logs_zero` |
| 5 | RNF-1 and RNF-2 measured | PASS | See below |
| 6 | Concurrency on PostgreSQL | PASS | `test_cleanup_alongside_deletes_resets_and_checks`, 20 repetitions: no failure in the service deletion, the reset or the check inserts. The two-process skip is shown by `TestClaim`. |
| 7 | API schema unchanged, CI green | PASS | Snapshot unchanged. PR #17, CI run 46545465683: `lint`, `format`, `typecheck`, `test` and `migrations` all pass (the last includes `schema_check` and the postgres suite). |
| 8 | Docs and the constitution | PASS | README Configuration and its retention notes, `docs/architecture.md` §13, the §12 trade-off and the §2 lifecycle; `.env.example`; the constitution exception (`e1370e5`); the 003c amendment note. |
| 9 | Demo log after the merge | PASS | PR #17 merged as `bc313fe`. `deploy.yml` run 46549965553 succeeded, then `live_checks smoke`: OK. The owner's Render log excerpt (2026-12-01 01:02:40 UTC): `Metrics cleanup started: cutoff=2026-11-01T01:02:40Z`, then `Metrics cleanup completed: deleted=0 cutoff=2026-11-01T01:02:40Z duration=0.9s`. That is 0.4 s after the start line, and 0.9 s in total including the run's first connection to Neon. |

## RNF-1 and RNF-2 (T9 measurement)

`python -m tools.retention_bench` against a throwaway database in the local compose PostgreSQL 15 (created and dropped). The real app ran (`python -m app.serve`) with the default settings. Dataset: 10 active services every 10 s, 1,000,000 checks 40 to 75 days old and 100,000 from the last 11 days.

The services point at a loopback address, so URL safety (spec 002) ends each check at once without network traffic. This stands in for the spec's "local stub that answers at once".

| Phase | `GET /health` p95 | `GET /api/v1/status` p95 | Samples |
|---|---|---|---|
| Baseline (retention 3650 days, nothing expired, 2 minutes) | 3 ms | 703 ms | 120 each |
| During the start-up cleanup run (defaults) | 4 ms | 480 ms | 113 each |

Run end line: `completed`, deleted=1000000, duration **112.4 s** (RNF-2: under 10 minutes). Batches: **1,001**. That is 1,000 full batches of 1,000, plus the final batch that found none, which ends a run (RF-5). The count is derived from the batch size and the end line, as the bench doesn't log batches. Every check stored during the run is within 10 s ± 2 s of the previous one for its service (RNF-1). Afterwards, 0 expired checks remained (100,230 stored).

The plan's earlier simulation (plan §0) gave 113.7 s, with a status p95 of 737 ms during the run and 844 ms at baseline.

## RNF-3 to RNF-7

| RNF | Result | Evidence |
|---|---|---|
| RNF-3 | PASS | Criterion 6 |
| RNF-4 | PASS locally | All existing tests pass. Two lifespan-order tests in `tests/test_demo_startup.py` gained the new steps (the cleanup start and stop, and the stop-signal chaining in demo-off mode); nothing else they assert changed. |
| RNF-5 | PASS | T1 rules tested first (they failed at import before the module existed). The run is tested with injected clocks. Deletion is tested on PostgreSQL. |
| RNF-6 | PASS | No new dependency, no migration (`schema_check` clean) |
| RNF-7 | PASS (estimate) | A run with nothing expired is one claim, one delete that finds nothing, and the unlock: milliseconds, hourly while awake. Neon is already awake with Render (003d heartbeat), so no added wakes (plan §9). |

## Mutation checks

- Without the claim release, `test_the_claim_is_released_after_a_run` fails. The first version of the test reused the same session and didn't catch it; it was fixed.
- Without the statement timeout, `test_statement_timeout_fails_the_run_with_the_error_type` hangs instead of failing. That still detects the missing timeout, but not cleanly. The run was killed, and the temporary test database it left was dropped.

## First `/sdd-validate` (2026-12-01): findings and fixes

The reviewer re-ran every check (all green) and found:

| # | Finding | Severity | Fix |
|---|---|---|---|
| 1 | A run that failed after committed batches logged `failed: deleted=0`, although those checks stayed deleted. The count only reached the end line on a normal return. This broke RF-13 and the principle 1 exception ("the number it deleted … whatever the outcome"). The tests only failed the first batch. | blocking | The count is kept in a progress object updated after each committed batch. New tests: `TestReviewFixes::test_a_failure_after_committed_batches_reports_them` (SQLite, third batch fails, `deleted=200`) and postgres `test_a_timeout_after_committed_batches_reports_them` (a real statement timeout on the third batch, `deleted=200`, 300 left). |
| 2 | If the injected clock raised, the error escaped `run_cleanup` with no start or end line. The worker then logged its traceback, message included. | non-blocking | The fallback cutoff uses the system's UTC time when the clock fails. The run logs a failed end line with the type only. Test: `test_a_failing_clock_still_logs_an_end_line_with_the_type_only`. |
| 3 | If something failed right after the claim was taken (for example its commit), the connection went back to the pool still holding the claim. | non-blocking | The claim is released in a `finally` from the moment it is attempted. Postgres test: `test_a_failure_right_after_the_claim_releases_it`. |
| 4 | If the demo lock was lost before the lifespan started the worker, the lost callback found no worker, and the worker could later run batches. | non-blocking | `stop_cleanup_worker()` sets a process-wide stop that a later worker also honors. Test: `test_a_worker_started_after_a_stop_never_runs`. |
| 5 | A second `start_cleanup_worker()` would orphan the first worker. | non-blocking | A module lock; starting again stops the previous worker. Test: `test_starting_again_stops_the_previous_worker`. |
| 6 | In the reset, taking the batch turn and closing the gate were outside the `try`. | non-blocking | Both are inside it now, and the turn is released in a nested `finally` after the gate opens. Test: `test_the_turn_is_released_if_closing_the_gate_fails`. |
| 7 | The RNF-2 batch count wasn't recorded, and the bench's checks stop at URL safety without making a real HTTP request. | non-blocking | Batch count added above (1,001). The stand-in is kept and stated: the bench measures the database and the API under cleanup, not the HTTP check path, which this spec doesn't change. |

Each new test failed before its fix. Local checks after the fixes:
- `ruff`, `format` and `mypy` clean;
- `pytest`: 1184 passed, coverage 97.4%;
- `pytest -m postgres`: 73 passed;
- `schema_check`: no differences.

## Re-validation (2026-12-01)

The reviewer re-ran every check on `d6018f1` and confirmed each finding resolved:
- a skipped run never unlocks a lock it doesn't hold;
- a failed claim attempt is released, or its connection is discarded;
- the reset releases the turn even if opening the gate fails.

The RF and RNF results are unchanged from the first validation, and RF-13 is now correct for failed runs. Optional note, applied: the worker module's docstring states the one-lifespan-per-process assumption behind the process-wide stop.

