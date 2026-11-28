# 003c - Demo mode: periodic reset and notice — tasks

Status: draft (awaiting approval)
Spec: `spec.md` (approved) · Plan: `plan.md` (approved 2026-11-28, including §12)

Rules for every task:
- Implement one task, then stop.
- Logic is written test first (red, then green).
- After each task, run `ruff check .`, `ruff format --check .`, `mypy` and `pytest` (coverage ≥ 88), chained with `set -o pipefail`.
- When a task touches persistence or PostgreSQL behaviour, also run `python -m tools.schema_check` and `pytest -m postgres --no-cov` (with `docker compose up -d db` and `TEST_POSTGRES_URL`).
- Time-based tests use an injected clock or injected waiters, never real waiting (RNF-4). Schedule tests use a real `BackgroundScheduler` (RNF-6).
- Commit each task with `Refs: specs/003c-demo-reset Tn`.

## Tasks

- [ ] **T1. Pure reset rules and reset settings, test first.**
  - Write `tests/test_demo_reset_rules.py` first, then `app/services/demo_reset_rules.py` (plan §6).
  - Add the seven `DEMO_RESET_*` settings, `ResetConfig` and `load_reset_config` to `app/core/demo_settings.py`, and extend `validate_demo_settings` (plan §4.1).
  - Add the commented settings to `.env.example`.

  RF-1, RF-6, RF-11, RF-12
  - Done when:
    - The tests failed first and pass after.
    - Slot tests cover the defaults, a non-zero anchor, an interval that doesn't divide 24 (drift), 168 h landing on Thursdays, `now` exactly on a slot, and `now` before the anchor on 1970-01-01.
    - `is_due` covers empty, earlier and equal. `clock_moved_back` is tested. `as_utc` covers naive and non-UTC aware values.
    - `next_reset_at` is tested in each state, with rounding up to the next second. `demo_notice` covers 1 hour and N hours.
    - Settings tests cover the defaults, each range, the anchor format (`00:00`, `23:59`, `24:00`, `7:00`, `07:0`, `07:00 `), and one combined error with 003a and 003d errors. 003d's start command reports 003c errors (`test_serve.py`).
    - The `.env.example` test passes, and all quality checks are green.

- [ ] **T2. The `demo_state` table.** Create the Alembic revision with `alembic revision`, the `DemoState` model and its metadata import (plan §3, §4.2), plus `tests/postgres/test_demo_state_migration.py`. RNF-2
  - Done when:
    - `python -m tools.schema_check` reports no differences.
    - The migration test passes: upgrade from `30fbc6a1211a`, a second row rejected by `ck_demo_state_single_row`, `timestamptz` stored, and the downgrade drops the table.
    - `pytest -m postgres --no-cov` and the default checks are green.

- [ ] **T3. Check results for deleted services.** Change `check_service_by_id` as in plan §7.8. Tests first in `tests/test_monitor.py`. RF-10, RNF-1
  - Done when the tests show, with demo mode on and off:
    - a service deleted after its check runs gets a WARNING and no metric;
    - a foreign-key `IntegrityError` on commit gets a WARNING and no metric;
    - any other storing error is still logged as today.

    The existing monitor tests pass unchanged, and all quality checks are green.

- [ ] **T4. Write gate and stop flag.** Write `tests/test_demo_gate.py` first, then `app/services/demo_gate.py` (`WriteGate`, `DemoWriteGateMiddleware`; plan §7.7) and, in `app/core/runtime.py`, `stopping` and `wrap_stop_signals()`. Register the middleware in `app/main.py`; it passes through without a coordinator. RF-7, RF-13
  - Done when the tests show, using an injected waiter:
    - writes pass while the gate is open, and non-writes pass while it is closed;
    - a held write proceeds when the gate opens;
    - the wait ending gives a 503 with `Retry-After` equal to the write wait and the exact body;
    - the waiting-writes limit gives a 503 at once;
    - in-progress counting works, and `drain` returns at once when idle and false for timeout 0;
    - `runtime.stopping` gets waiting writes a 503 without processing them;
    - a 429 from an outer stand-in middleware is never held;
    - `wrap_stop_signals` sets `stopping` and calls the previous handler;
    - demo mode off changes nothing, and the OpenAPI snapshot is unchanged.

    All quality checks are green.

- [ ] **T5. Schedule reconciliation.** Add `schedule_lock` and `reconcile_schedules(first_check_ids)` to `app/workers/scheduler.py` (plan §7.4). Tests first in `tests/test_schedule_reconcile.py`, with a real `BackgroundScheduler`. RF-5, RNF-6
  - Done when the tests show:
    - a missing job is added;
    - a wrong interval is replaced;
    - jobs of deleted or inactive services are removed;
    - a correct job is untouched (same job, same `next_run_time`);
    - first-check jobs are added for the given ids;
    - a `schedule_service` call during reconciliation waits its turn, and its change survives.

    The existing scheduler and service tests pass unchanged, and all quality checks are green.

- [ ] **T6. The reset transaction.**
  - Make `apply_seed_plan` return `SeedResult(seeded_ids, changed_ids)`, while `seed_at_startup` keeps returning every seeded id.
  - Add `run_reset_transaction` and `load_last_completed_slot` in `app/services/demo_reset.py` (plan §7.3).
  - Tests first in `tests/test_demo_reset.py` (SQLite).

  RF-4, RF-8, RF-9 (database unchanged on failure)
  - Done when the tests show:
    - visitor services and their metrics are deleted explicitly;
    - seeded and ordinary services and their metrics are kept, and seeds are corrected;
    - `changed_ids` holds only rows that were created, adopted from another origin or reactivated;
    - the slot is stored in the same commit;
    - a lock check returning false rolls back with nothing changed;
    - elapsed time over the maximum between statements rolls back with nothing changed (injected monotonic clock);
    - an error mid-transaction leaves data and slot unchanged.

    The 003a seeding tests pass unchanged, and all quality checks are green.

- [ ] **T7. The coordinator.** Add `ResetCoordinator.check_due`, the clock-back replacement, the retry, reconciliation with `reconcile_pending`, and the `on_committed` callbacks (plan §4.3, §7.2, §7.5). Tests first in `tests/test_demo_reset.py`, with an injected clock, gate, lock check, reconciler and retry scheduler. RF-4, RF-5, RF-6, RF-9, RF-11
  - Done when the tests show:
    - Due cases: first start (empty slot), after downtime, at a slot, by the poll after a missed slot, and several missed slots giving one reset.
    - The slot fixed at start, with a newer slot after a long reset giving one more reset.
    - Nothing starting during a running reset, and slot and poll doing nothing while a retry is pending.
    - On success: the order commit → reconcile → `on_committed` → gate open.
    - On failure: the database unchanged, the state `retry_pending`, a retry at now + delay, and reconciliation and gate opening without `on_committed`.
    - A drain timeout failing the attempt and reopening the gate.
    - A failed reconciliation: error logged, gate opened, retried by the next poll.
    - The clock moving back: warning, slot replaced, no reset, taking turns with a running reset.

    All quality checks are green.

- [ ] **T8. Demo jobs, startup wiring and the notice.**
  - Add `app/workers/demo_jobs.py` (plan §7.6).
  - Wire the lifespan in the RF-2 order (plan §7.1), with shutdown stopping the demo jobs.
  - Add the `GET /` notice fields (plan §8).
  - Make 003d's `stop_demo_jobs` also stop the demo scheduler.

  Tests in `tests/test_demo_jobs.py` and `tests/test_demo_startup.py`. RF-2, RF-6, RF-12, RF-13, RF-14
  - Done when the tests show:
    - The startup order with recording fakes: marker → seed → due reset → scheduler with seeded ∪ changed first checks → demo jobs. A failed startup reset still starts. Seeding comes before the catch-up reset, so an adopted visitor service keeps its history.
    - The demo jobs' configuration: their own scheduler, grace = poll interval, coalesce, `max_instances` 1, and the slot job first firing at the next slot.
    - A demo job still runs while 10 slow check jobs occupy the check scheduler (real schedulers, short intervals).
    - `GET /` fields in the idle, due, running and retry-pending states, read without touching the database (a session factory that raises), and absent with demo mode off.
    - Demo mode off: no coordinator, no demo jobs, and the stored slot kept.
    - The OpenAPI snapshot is unchanged, and all quality checks are green.

- [ ] **T9. PostgreSQL tests and the benchmark.**
  - Add `tests/postgres/test_demo_reset.py` (plan §10, PostgreSQL column).
  - Add `tools/reset_benchmark.py` (plan D10).

  RNF-3, RNF-5, RF-8, RF-10, RF-11
  - Done when `pytest -m postgres --no-cov` passes, including:
    - reset atomicity with the slot in the same commit;
    - the statement timeout rolling back (max 1 s);
    - an idle-in-transaction stall rolling back, reported as `stalled in transaction`;
    - a check in flight during a reset storing nothing, with a warning;
    - the slot stored and read back time-zone aware, as UTC.

    In addition:
    - `python -m tools.reset_benchmark` runs against the compose database, and its time is recorded for T10 (target under 2 s);
    - the default suite and the quality checks are green.

- [ ] **T10. Docs, constitution, validation.** Update:
  - `docs/architecture.md`: new §9 "Periodic reset (spec 003c)", pointers from §7 and §8, and the trade-offs moved to §10;
  - `docs/SPEC.md`: a scope line;
  - `README.md`: a "Periodic reset" summary, the settings and the updated warning;
  - `docs/constitution.md`: an "Approved exceptions" list (specs 001 and 003c), with no principle text changed;
  - `AGENTS.md`: the `GET /` note;
  - `specs/003c-demo-reset/validation.md`: the evidence, including the RNF-3 benchmark;
  - a manual compose run with demo mode on: a reset at startup on a fresh database, then a short `DEMO_RESET_INTERVAL_HOURS=1` slot or a forced due reset; `GET /` fields; a write held during a reset.

  RF-3, RF-15, RNF-1, RNF-7
  - Done when:
    - the docs match the code (settings, slot formula with drift and Thursdays, states, bounds, 503, notice, startup time, first-start and re-enable behaviour, the exception);
    - the OpenAPI snapshot test is green;
    - CI is green on a PR (pushed with the owner's confirmation).

## Coverage check

| Req | Tasks |
|---|---|
| RF-1 | T1 |
| RF-2 | T8 |
| RF-3 | T10 |
| RF-4 | T6, T7 |
| RF-5 | T5, T7 |
| RF-6 | T1, T7, T8 |
| RF-7 | T4 |
| RF-8 | T6, T9 |
| RF-9 | T6, T7 |
| RF-10 | T3, T9 |
| RF-11 | T1, T7, T9 |
| RF-12 | T1, T8 |
| RF-13 | T4, T8 |
| RF-14 | T8 |
| RF-15 | T1 (`.env.example`), T10 |
| RNF-1 | T3, T4, T8, T10 (OpenAPI snapshot, unchanged suite) |
| RNF-2 | T2 |
| RNF-3 | T9, T10 |
| RNF-4 | T1, T4, T7, T8 |
| RNF-5 | T2, T9 |
| RNF-6 | T5, T8 |
| RNF-7 | every task (quality checks) |
| RNF-8 | T1 to T9, item by item as in plan §10 |

## Size note
The spec has 15 RFs, and the list stays at 10 tasks only by combining related work: T1 combines the rules and the settings, T8 combines the jobs, the wiring and the notice. T4, T7 and T8 are the largest, probably more than 30 minutes each. If you'd prefer strictly small tasks, the natural split is 003c-1 (T1 to T6: rules, storage, RF-10, gate, reconciliation, transaction) and 003c-2 (T7 to T10: coordinator, wiring, PostgreSQL, docs). That would need the spec split into two specs, so I'm proposing to keep one spec with these 10 tasks.
