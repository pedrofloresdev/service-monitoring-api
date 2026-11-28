# Validation - 003c Demo mode: periodic reset and notice

**Verdict (2026-11-28): SPEC FULFILLED.**
- Re-validation (reviewer on Sonnet, HEAD `5ed100d`): findings 1 and 3 are closed, and nothing regressed.
  - Gates: 824 passed (97.40% coverage), 41 postgres tests, schema check clean, benchmark 0.063 s, OpenAPI snapshot unchanged.
  - CI: PR #10 run 46184633382 on `5ed100d`, all 5 checks pass.
  - The take-over after `retry_at` was judged a faithful reading of RF-6 and RF-9.
- Non-blocking notes from the re-validation, not fixed:
  - **N1:** after a backward clock jump while a retry is pending, `retry_at` keeps its old future time. A slot that becomes due before the clock reaches it waits until then, or until a restart. This is bounded and needs both conditions at once.
  - **N2:** the take-over is stated in architecture §9 and in the code, not in the spec text.
- First `/sdd-validate` (reviewer on Sonnet, 2026-11-28): NOT FULFILLED, on one blocking finding.
  - **Finding:** a retry whose one-off job was discarded (it fired later than the misfire grace, for example on a paused machine) or skipped (it fired while another trigger held the turn) was never re-armed. The state stayed `retry_pending`, and polls and slots did nothing, so resets stalled until a restart (RF-9).
  - **Non-blocking, fixed together:** the retry delay was counted from the start of the attempt instead of from the failure.
  - **Non-blocking, accepted:** the elapsed-time check is per step (the seeding and slot-storing steps hold more than one statement; each statement is still bounded by `statement_timeout`). Also, a real SIGTERM through uvicorn and the "no request worker occupied" claim are verified by reading only.
- **Fix (the commit after `92275ce`):** once `retry_at` has passed, the next slot or poll does the retry itself. `retry_at` is now counted from when the failure is detected. Architecture §9 is updated.
- **New tests:**
  - `test_a_missed_retry_job_is_taken_over_once_the_retry_time_has_passed` (poll and slot);
  - `test_a_skipped_retry_is_taken_over_by_the_next_poll`;
  - `test_retry_delay_counts_from_when_the_failure_is_detected`.

  All four failed before the fix.
- **Gates after the fix:** 824 passed, ruff and mypy clean.

Local evidence was collected on 2026-11-28 on WSL2, with Python 3.11, Docker and PostgreSQL 15.19. `/sdd-validate` re-runs everything rather than trusting this file.

Branch: `feature/003c-demo-reset`.

Commits:

| Task | Commit |
|---|---|
| Plan | `c74d6ca`, `cdbd866` (verified PostgreSQL facts) |
| T1 | `c7012a2` |
| T2 | `50f67ec` |
| T3 | `9eaac2a` |
| T4 | `506843e` |
| T5 | `a35e8b6` |
| T6 | `65da561` |
| T7 | `8b5f3dd` |
| T8 | `d15cc31` |
| T9 | `90269c0` |
| T10 | this commit |

## Completion criteria

| Criterion | Result | Evidence |
|---|---|---|
| Resets run at the configured UTC slots, catch up after downtime and missed slots (also with busy check workers), retry after failure, roll back past the maximum duration, and leave exactly one schedule per active service at its current interval | PASS | See "Evidence for the first criterion" below |
| Visitor data is removed. Seeded and ordinary services keep their checks | PASS | `TestResetTransaction` covers deleted visitor services and their checks, kept seeded and ordinary checks, and seeds corrected, adopted, reactivated and created. PostgreSQL `test_reset_commits_data_and_slot_together`. Compose: visitor services deleted at startup and at the slot; seed `Example` kept |
| Writes during a reset either complete after it or get the 503 within the write wait. Excess waiting writes get the 503 at once | PASS | `tests/test_demo_gate.py` covers proceeding when the gate opens, the 503 body and `Retry-After` after the wait, the waiting limit rejecting at once, reads served, and a 429 never held. Compose: during the held reset, `POST` returned `503` after 5.0 s with `retry-after: 5` and the exact body; after the reset, a `POST` returned 201 |
| `GET /` shows the notice and the correct `next_reset_at` in each state in demo mode, and is unchanged with demo mode off | PASS | `TestRootNotice` covers idle, due, running and retry pending, never touching the database, and the fields absent with demo mode off. The OpenAPI snapshot is unchanged. Compose: `Demo data resets every 24 hours.` with the next midnight; `every 1 hour.` with the next hourly slot; the current time during the held reset (`2026-11-28T19:37:04Z`); the following slot after it |
| The RNF-3 benchmark is measured and recorded. Docs, the constitution's exceptions list and the AGENTS.md note are updated per RF-15. Quality checks green in CI | PASS | Benchmark: three runs of `python -m tools.reset_benchmark` took 0.051 s, 0.077 s and 0.066 s, against a target under 2 s. Each run deleted 20 visitor services and 5760 checks and kept 5 seeds with 2016 checks each. Docs: `docs/architecture.md` §9 (with pointers from §2, §7 and §8), `docs/SPEC.md`, the README "Periodic reset" section, the `docs/constitution.md` "Approved exceptions" list (specs 001 and 003c, no principle text changed), the `AGENTS.md` `GET /` note, and `.env.example`. Local checks: listed below |

### Evidence for the first criterion

**Automated, on SQLite** (`tests/test_demo_reset.py`, `TestDueChecks` and `TestSuccessAndFailure`, with an injected clock):
- the first start, after downtime (one reset for several missed slots), at a slot, and by the poll;
- the slot fixed at the start of a reset;
- nothing starting during a running reset, and nothing during a pending retry;
- the retry, and another retry after a failing one;
- the elapsed-time rollback.

**Automated, other files:**
- `tests/test_demo_jobs.py::test_demo_job_runs_while_check_workers_are_busy`: 10 blocked check workers, and the poll still ran within 2.5 s.
- `tests/test_schedule_reconcile.py`, with a real scheduler: added, replaced, removed, an untouched timer, first checks, and taking turns with requests (mutation-checked: without the lock in `schedule_service` the test fails).

**Automated, on PostgreSQL:**
- `test_statement_timeout_rolls_back` and `test_idle_in_transaction_stall_rolls_back`, both mutation-checked: without the `SET LOCAL` statements both fail.

**Manual compose runs** (throwaway database `check_reset`, dropped afterwards):
- **First start:** `Demo reset completed for slot 2026-11-28T00:00:00Z`, before the scheduler started.
- **Restart after the stored slot was moved back:** a catch-up reset deleted the visitor service.
- **Hourly slot at 19:37 UTC:** the reset started on time and was held by a lock on `services`.
- **Schedules:** the log showed `Schedules reconciled: 0 added or changed, 1 removed`.

## Requirements

| Req | Result | Evidence |
|---|---|---|
| RF-1 | PASS | `TestResetSettings`. `TestValidateDemoSettings` reports 003a, 003d and 003c errors together. `test_serve.py::test_every_invalid_demo_setting_at_once` includes `DEMO_RESET_ANCHOR` |
| RF-2 | PASS | `TestLifespan::test_startup_order`: validate, seed, coordinator, `check_due startup reconcile=False`, scheduler with seeded ∪ reset ids, demo jobs, wrap signals. Also: a failed startup reset still starts, seeding comes before the catch-up reset (history of an adopted visitor service kept), and seeding failure refuses startup. The marker check is 003d's existing test |
| RF-3 | PASS | Documented in architecture §9 "Startup time"; 003d's 180 s start period is unchanged |
| RF-4 | PASS | `TestResetTransaction`, `TestDueChecks::test_slot_is_fixed_when_the_reset_starts`, the drain timeout, and the lock not confirmed causing a rollback |
| RF-5 | PASS | Order: commit → reconcile → `committed` → open. Reconciliation failure: gate opened, retried by the poll. `test_schedule_reconcile.py`. First checks only for changed seeds |
| RF-6 | PASS | `TestDueChecks`, `tests/test_demo_jobs.py` (configuration, busy check workers) |
| RF-7 | PASS | `tests/test_demo_gate.py`, and the compose 503 |
| RF-8 | PASS | Elapsed-time rollback (SQLite and PostgreSQL), statement timeout and idle stall on PostgreSQL |
| RF-9 | PASS | `test_failure_rolls_back_retries_reconciles_and_opens_without_notifying`, the retry tests, and the retry take-over tests added after the first validation |
| RF-10 | PASS | `TestDeletedServiceCheck` (demo mode on and off, the foreign-key path, other errors still errors). PostgreSQL `test_check_in_flight_during_a_reset_stores_nothing`: the insert waited behind the reset, then got a warning and stored nothing |
| RF-11 | PASS | `TestClockMovedBack`, `test_nothing_starts_while_a_reset_runs` (a clock jump waits its turn). PostgreSQL `test_slot_is_stored_time_zone_aware` |
| RF-12 | PASS | `TestNotice` (rules and coordinator), `TestRootNotice`, compose |
| RF-13 | PASS | `test_stop_during_the_wait_rejects_even_if_the_gate_opens`, `test_stopping_rejects_a_new_write_while_closed`, `test_wrap_stop_signals_sets_stopping_and_calls_the_previous_handler`. The demo scheduler shuts down with `wait=False`; atomicity on PostgreSQL |
| RF-14 | PASS | `test_demo_mode_off_starts_no_demo_machinery`: no coordinator, no gate, `GET /` unchanged |
| RF-15 | PASS | Docs listed above |
| RNF-1 | PASS | The existing suite is unchanged. The OpenAPI snapshot test passes. RF-10 is the only change with demo mode off |
| RNF-2 | PASS | Migration `a9574b57afaf`. `tests/postgres/test_demo_state_migration.py`. `tools.schema_check` reports no differences |
| RNF-3 | PASS | Benchmark above |
| RNF-4 | PASS | Injected clock and waiters. Real waits only where a real scheduler is required (RNF-6) |
| RNF-5 | PASS | `tests/postgres/test_demo_reset.py` (7 tests) |
| RNF-6 | PASS | `test_schedule_reconcile.py`, `test_demo_jobs.py` with real `BackgroundScheduler`s |
| RNF-7 | PASS | `ruff check .` is clean and `ruff format --check .` reports 120 files formatted. `mypy` finds no issues in 76 files. `pytest`: 824 passed after the validation fix, coverage at or above the floor. `python -m tools.schema_check` reports no differences. `pytest -m postgres --no-cov`: 41 passed |
| RNF-8 | PASS | Each listed item maps to the tests above |

## Notes

**Plan facts.** The PostgreSQL facts in plan §1 were verified before approval on 2026-11-28. One detail changed the plan: a stall ended by the idle-in-transaction timeout shows up as a closed connection, with no SQLSTATE. It is reported as `stalled in transaction`.

**A visitor service on a seed's URL.** RF-4 deletes visitor services first and then applies the seeds. So during a reset, a visitor service on a seed's URL is deleted and the seed is created fresh. Adoption with history happens at startup, where seeding runs before the catch-up reset (RF-2). Two tests document this: `test_visitor_service_on_a_seed_url_is_deleted_and_the_seed_created` and `test_seeding_before_the_catch_up_reset_keeps_an_adopted_visitor_history`.

**The last completed slot is held in memory** (RF-12). Changing `demo_state` directly while the process runs doesn't make a reset due until the next restart. The manual run confirmed this, so the catch-up was shown with a restart instead.

**How the manual held-write check worked.** It used `DEMO_RESET_INTERVAL_HOURS=1`, an anchor two minutes ahead, and an `ACCESS EXCLUSIVE` lock on `services` held from 5 s before the slot to 9 s after it.

## Pending

None. Merge PR #10 (owner).
