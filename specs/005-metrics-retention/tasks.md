# 005 - Metrics retention: tasks

Status: approved (2026-11-30)
Spec: `spec.md` (approved 2026-11-30) · Plan: `plan.md` (approved 2026-11-30)

Rules for every task:
- Implement one task, then stop.
- Logic is written test first (red, then green).
- After each task, run `ruff check --fix`, then `ruff check .`, `ruff format --check .`, `mypy` and `pytest` (coverage ≥ 88), chained with `set -o pipefail`.
- When a task touches deletion, the claim or the reset, also run `pytest -m postgres --no-cov` (with `docker compose up -d db` and `TEST_POSTGRES_URL`) and `python -m tools.schema_check`.
- Time uses injected clocks and wait functions, never real sleeping in the default suite.
- Commit each task with `Refs: specs/005-metrics-retention Tn`.

## Tasks

- [x] **T1. Pure rules, test first.** Write `tests/test_retention_rules.py` first, then `app/services/retention_rules.py` (plan §3). RF-1, RF-2, RF-9, RF-13, RNF-5
  - The rules: `minimum_retention_days`, `require_digits`, `cutoff`, `budget_exhausted`, `Outcome`, `RunResult`, `start_line`, `end_line` and `SKIP_LINE`.
  - Done when the tests failed first and pass after, covering:
    - `minimum_retention_days` for 3, 0 and -1;
    - `require_digits`: `"30"` and `30` accepted; `"30.0"`, `" 30"`, `"+30"`, `"3_0"`, `"-1"` and `""` rejected with the exact message;
    - `cutoff`: subtraction in UTC from an aware time in another offset, and a naive time rejected;
    - `budget_exhausted` just below, at and above the interval;
    - the exact start, end (each outcome, zero deleted, an error type) and skip lines, with INFO or WARNING levels.

- [x] **T2. The five settings.** Add them to `app/core/config.py` (plan §2), with the digits-only and minimum-retention validators. Add commented entries to `.env.example`. Tests first in `tests/test_retention_settings.py`. RF-1, RF-2
  - Done when the tests show:
    - the defaults;
    - each lower and upper bound accepted, and one past each refused;
    - digits-only refusals;
    - the pause refusing `nan`, `inf` and `-0.1`;
    - a retention of 3 refused with `FAIL_THRESHOLD` 3, with the reason naming both settings;
    - `FAIL_THRESHOLD` 30 with the default retention refused, and with 31 accepted;
    - an invalid `FAIL_THRESHOLD` reported alone;
    - `python -m app.serve` (through `serve.main`) logging `Invalid settings:` with one line per error and exit 1;
    - the `.env.example` test passing, and all quality checks green.

- [x] **T3. The cleanup run on SQLite.** `app/services/retention.py`: `batch_turn`, `delete_batch` and `run_cleanup` (plan §4), with the PostgreSQL-only parts (claim, statement timeout) behind the dialect check. Tests first in `tests/test_retention.py`. RF-5, RF-6, RF-9, RF-10 (cleanup side), RF-11, RF-12 (run side), RF-13
  - Done when the tests, with an injected clock, monotonic clock and `wait`, show:
    - expired checks of active, paused, seeded and visitor services deleted;
    - newer checks and every service kept;
    - batches of the configured size, with the pause after each full batch;
    - the run completing on a short batch, and a run with nothing expired making one delete and logging `deleted=0`;
    - the budget giving "stopped early";
    - a stop before a batch or during the pause giving "stopped";
    - `batch_turn` held by another thread making the run wait, then continue, with the wait counted in the budget;
    - a failing connection giving a WARNING end line with the error type and not the message;
    - the start line logged before the first delete;
    - all quality checks green.

- [x] **T4. The cleanup run on PostgreSQL.** Add the claim and the statement timeout, and write `tests/postgres/test_retention.py` (plan §10, PostgreSQL). RF-6, RF-8, RF-11, RNF-3
  - Done when the postgres tests pass:
    - the 1 µs boundary on each side;
    - a statement timeout of 1 s under `LOCK TABLE … ACCESS EXCLUSIVE` from another connection giving a failed run with the error type;
    - two engines starting runs together, so one runs and one logs the skip line with no start line;
    - the claim released after the holder's backend is terminated;
    - 20 repetitions of a cleanup (batch 100) alongside a cascading service deletion, `run_reset_transaction` on visitor data and check inserts, with no failure outside the cleanup;
    - `hours=8760` after a cleanup returning only stored checks, with a matching `total` (RF-16);
    - `schema_check` showing no differences, and all quality checks green.

- [x] **T5. The worker.** `app/workers/retention_worker.py` (plan §5). Tests first in `tests/test_retention_worker.py`. RF-3, RF-4, RF-7, RF-11, RF-12
  - Done when the tests show:
    - `start_cleanup_worker` returning at once, with the first run on a daemon thread named `metrics-cleanup`;
    - the next run one interval after the previous one ended (fake wait);
    - an exception from a run logged without ending the loop;
    - each stop source (`stop_cleanup_worker`, `runtime.stopping`) ending the loop without a join;
    - with a run blocked on an `Event`, a real `BackgroundScheduler` interval job still firing on time (RF-7);
    - all quality checks green.

- [x] **T6. Wiring: lifespan, stop signals, lock loss, reset turn.** `app/main.py`, `app/serve.py`, `app/services/demo_reset.py` and `tests/conftest.py` (plan §6, §7). RF-3, RF-10, RF-12
  - Done when the tests show:
    - in `tests/test_demo_startup.py` (both modes; the demo-off case is in the existing demo-off test, so no new file was needed), `start_cleanup_worker` called after the last start-up step in both modes, `stop_cleanup_worker` first at shutdown, and `wrap_stop_signals` called in demo-off mode;
    - in `tests/test_serve.py`, the lock-lost callbacks include `stop_cleanup_worker`;
    - in `tests/test_demo_reset.py`, a reset waiting for `batch_turn` held by a fake batch before it closes the gate, and running unchanged when it's free;
    - every existing test passing unchanged in what it asserts, the OpenAPI snapshot unchanged, the postgres suite green, and all quality checks green.

- [ ] **T7. Documentation.** README (Configuration, API notes), `docs/architecture.md` (new §13, a §12 trade-off, and the §2 lifecycle line), following RF-17. RF-17
  - Done when the docs cover every RF-17 bullet:
    - the settings, defaults and ranges;
    - history as the period plus up to about two cleanup intervals;
    - the average over stored checks;
    - a service missing from the aggregated status after all its checks expire;
    - disk space not shrinking at once;
    - the application clock versus the database clock;
    - the direct-endpoint requirement for the cross-process claim.

    All quality checks green.

- [ ] **T8. Measurement tool.** `tools/retention_bench.py` with unit tests for its pure helpers (plan §10). RNF-1, RNF-2
  - Done when:
    - the helper tests pass (p95, gap analysis against interval ± 2 s);
    - `--help` documents the steps;
    - a dry run against a scratch PostgreSQL loads the dataset;
    - mypy and ruff are clean.

- [ ] **T9. Measure, PR and validation.**
  - Run the RNF-1 and RNF-2 measurement with the real app on a scratch PostgreSQL 15, and record the figures in `validation.md`.
  - **Owner:** OK to push and open the PR.
  - Get CI green. **Owner:** merge.
  - After the automatic deploy, check that the demo's log shows a completed start-up run. **Owner:** this needs a screenshot or excerpt of the Render log.

  RNF-1, RNF-2, RNF-4, completion criteria 5, 7, 9
  - Done when:
    - RNF-1 passes (both p95 under 1 s, checks within ± 2 s) and RNF-2 passes (under 10 min), with the figures recorded;
    - CI is green on the PR;
    - after the merge, the demo shows `Metrics cleanup completed`.

## RF coverage

| RF / RNF | Tasks |
|---|---|
| RF-1, RF-2 | T1, T2 |
| RF-3, RF-4 | T5, T6 |
| RF-5, RF-6 | T3, T4 |
| RF-7 | T5 |
| RF-8 | T4 |
| RF-9 | T1, T3 |
| RF-10 | T3, T6 |
| RF-11 | T3, T4, T5 |
| RF-12 | T3, T5, T6 |
| RF-13 | T1, T3 |
| RF-14, RF-15 | T6 (OpenAPI snapshot, existing tests) |
| RF-16 | T4 |
| RF-17 | T7 |
| RNF-1, RNF-2 | T8, T9 |
| RNF-3 | T4 |
| RNF-4 | every task |
| RNF-5 | T1, T3 |
| RNF-6 | no migration or dependency in any task |
| RNF-7 | plan §9; the demo log in T9 |
