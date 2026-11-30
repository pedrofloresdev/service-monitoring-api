# Plan - 005 Metrics retention

Status: approved (2026-11-30)
Spec: `specs/005-metrics-retention/spec.md` (approved 2026-11-30). No code is written in this phase.

## 0. Measured before deciding (2026-11-30)

Throwaway container `postgres:15` (local Docker, removed afterwards), migrated to head with `alembic upgrade head`. Data: 10 services, 1,000,000 checks 40 to 75 days old and 100,000 checks from the last 11 days (161 MB with indexes).

| Probe | Result |
|---|---|
| Query plan of the batch `DELETE … WHERE id IN (SELECT id … WHERE checked_at < :cutoff ORDER BY checked_at LIMIT 1000 FOR UPDATE SKIP LOCKED)` | uses the existing `ix_metrics_checked_at` (index scan with `LockRows` and `Limit`), then `ix_metrics_id`. **No new index is needed.** |
| One batch of 1,000, 100 batches in a row | median 7.7 ms, p95 10.4 ms, max 54.7 ms |
| `get_services_status` alone at 1.1 M rows, 20 calls | p95 633 ms, median 543 ms. It is already slow before any cleanup: the per-service average reads every stored check (a pre-existing cost, out of scope) |
| **RNF-1 and RNF-2 simulation with the defaults** (batch 1,000, pause 0.1 s, statement timeout 30 s). One thread called `get_services_status` once a second; another inserted one check per service every 10 s (10 services). | **Baseline** (2 min, no cleanup): status p95 844 ms, median 608 ms, 120 samples. **During cleanup:** 1,000,000 deleted in **113.7 s** over 1,001 batches; status p95 **737 ms**, median 453 ms, max 857 ms, 114 samples; check rounds every 9.92 to 10.07 s. |
| Pydantic v2 parsing of `int` settings | accepts `"30.0"`, `" 30"`, `"+30"` and `"3_0"` as 30; rejects `"30e0"` |

Conclusions:
- The spec defaults meet RNF-2: 114 s against 10 minutes.
- They meet RNF-1 in this simulation: status p95 737 ms against 1 s, checks on time.
- Status latency is dominated by the existing query and falls as rows are deleted. The margin under 1 s comes from that query, not from the cleanup. The final RNF-1 figure is measured against the real app at validation (T9), as the spec defines.
- RF-2's "decimal digits only" needs its own check before pydantic converts the value.
- No owner decision is needed: the defaults hold and no index is required (RNF-6).

## 1. Files and responsibilities

| File | Change | Responsibility | RFs |
|---|---|---|---|
| `app/services/retention_rules.py` | new | Pure rules: cutoff, time budget, minimum retention, digits-only check, outcomes, exact log lines | RF-1, RF-2, RF-9, RF-13 |
| `app/core/config.py` | modify | The five settings, their bounds, the digits-only and minimum-retention validators | RF-1, RF-2 |
| `app/services/retention.py` | new | `run_cleanup()`: the cross-process claim, batches, statement timeout, reset turn, stop, budget, logging. `batch_turn`, the in-process lock shared with the reset | RF-5 to RF-13 |
| `app/workers/retention_worker.py` | new | The daemon thread: start-up run, fixed delay, stop event; `start_cleanup_worker()` and `stop_cleanup_worker()` | RF-3, RF-4, RF-7, RF-11, RF-12 |
| `app/main.py` | modify | Start the worker as the last start-up step in both modes. Stop it first at shutdown. Chain the stop-signal handler in demo-off mode too | RF-3, RF-12 |
| `app/serve.py` | modify | Register `stop_cleanup_worker` as a demo-lock-lost callback | RF-12 |
| `app/services/demo_reset.py` | modify | `_reset` takes `batch_turn` before closing the write gate and holds it until the reset ends | RF-10 (003c RF-8 amendment) |
| `tests/conftest.py` | modify | The `client` fixture also patches `start_cleanup_worker` and `stop_cleanup_worker`, as it does for the scheduler | RNF-4 |
| `tests/test_retention_rules.py` | new | Pure-rule tests, written first | RNF-5 |
| `tests/test_retention_settings.py` | new | Settings validation (the existing `tests/test_demo_settings.py` covers demo settings only) | RF-1, RF-2 |
| `tests/test_retention.py` | new | `run_cleanup` on SQLite with injected clock, monotonic clock, stop event and pause | RF-5, RF-6, RF-9 to RF-13 |
| `tests/test_retention_worker.py` | new | Thread start, fixed delay, stop, survival after errors, checks unaffected while blocked | RF-3, RF-4, RF-7, RF-11, RF-12 |
| `tests/test_demo_startup.py` (lifespan, demo on), a new `tests/test_lifespan.py` (demo off), `tests/test_serve.py`, `tests/test_demo_reset.py` | modify / new | Lifespan order, lock-loss callback, reset waiting for a batch | RF-3, RF-10, RF-12 |
| `tests/postgres/test_retention.py` | new | Microsecond boundary, statement timeout, cross-process claim, concurrency | RF-6, RF-8, RF-11, RNF-3 |
| `tools/retention_bench.py` and `tests/test_retention_bench.py` | new | RNF-1 and RNF-2 measurement against a running app (T9) | RNF-1, RNF-2 |
| `README.md`, `docs/architecture.md` (new §13 and a §12 trade-off), `.env.example` | modify | RF-17 | RF-17 |

The API, its schemas and the OpenAPI snapshot don't change (RF-14), and the status and metrics code doesn't change (RF-15, RF-16). There are no migrations, dependencies, Docker or deploy files.

## 2. Settings (RF-1, RF-2)

In `Settings`, after `FAIL_THRESHOLD` so its value is available to the validator:

| Setting | Type and bounds | Default |
|---|---|---|
| `METRICS_RETENTION_DAYS` | `int`, `le=3650`, and at least `minimum_retention_days(FAIL_THRESHOLD)` | 30 |
| `METRICS_CLEANUP_INTERVAL_MINUTES` | `int`, `ge=5, le=1440` | 60 |
| `METRICS_CLEANUP_BATCH_SIZE` | `int`, `ge=100, le=100000` | 1000 |
| `METRICS_CLEANUP_BATCH_PAUSE_SECONDS` | `float`, `ge=0, le=10, allow_inf_nan=False` | 0.1 |
| `METRICS_CLEANUP_STATEMENT_TIMEOUT_SECONDS` | `int`, `ge=1, le=300` | 30 |

- A `mode="before"` validator on the four whole-number settings rejects any string that isn't only decimal digits (`require_digits`). Its message is: `must be a whole number written with decimal digits only`. That is the wording demo settings already use.
- An after-validator on `METRICS_RETENTION_DAYS` reads `info.data["FAIL_THRESHOLD"]` and raises `must be at least FAIL_THRESHOLD + 1 (<n>) days` when the value is lower. If `FAIL_THRESHOLD` itself failed validation it isn't in `info.data`, so only its own error is reported.
- `minimum_retention_days(t) = max(1, t + 1)`, which covers thresholds below 1.
- Refusal is unchanged: `Settings()` runs at import, and `python -m app.serve` already catches `ValidationError` and logs `_settings_errors()` (`Invalid settings:` plus one `  - <setting>: <reason>` line per error). Pydantic's bound messages ("Input should be less than or equal to 3650") name the limit.

## 3. Pure rules (`retention_rules.py`, RNF-5)

```text
minimum_retention_days(fail_threshold) -> max(1, fail_threshold + 1)
require_digits(value) -> value; raises ValueError unless value is an int, or a str of [0-9]+
cutoff(now, days) -> now.astimezone(UTC) - timedelta(days=days)   # now must be aware
budget_exhausted(started, now, interval_seconds) -> now - started >= interval_seconds   # monotonic seconds

Outcome = "completed" | "stopped early" | "stopped" | "failed"
RunResult(outcome, deleted, cutoff, duration_seconds, error_type | None)

start_line(cutoff)   -> "Metrics cleanup started: cutoff=2026-11-30T12:00:00Z"
end_line(result)     -> (INFO, "Metrics cleanup completed: deleted=1234 cutoff=2026-11-30T12:00:00Z duration=12.3s")
                        (WARNING, "Metrics cleanup failed: deleted=0 cutoff=… duration=0.0s error=OperationalError")
SKIP_LINE            =  "Metrics cleanup skipped: another process is running one"
```

- The cutoff is formatted with the existing `format_utc` (ISO 8601, `Z`, whole seconds in the log; the full value is used in the query).
- The duration has one decimal.
- `error_type` is `type(exc).__name__` only (RF-13).

## 4. The cleanup run (`retention.py`)

```text
batch_turn = threading.Lock()        # shared with the demo reset (RF-10)

run_cleanup(engine, cfg, *, clock, monotonic, stop: Event, wait=stop.wait) -> RunResult | None
    started = monotonic(); deleted = 0; cut = None
    with engine.connect() as conn:                       # the one pool connection (RF-7)
        if postgres and not try_claim(conn):            # session advisory lock (RF-8)
            log INFO SKIP_LINE; return None             # skipped run: no start line
        try:
            cut = cutoff(clock(), cfg.retention_days)
            log INFO start_line(cut)                     # before any batch (RF-13)
            loop:
                if stop.is_set(): outcome = stopped; break
                if budget_exhausted(started, monotonic(), cfg.interval_s): outcome = stopped early; break
                if not take_turn(): continue             # waits while a reset holds batch_turn,
                                                         # 0.5 s slices, re-checking stop and budget
                try:
                    with conn.begin():
                        if postgres: SET LOCAL statement_timeout = '<cfg.timeout>s'
                        n = delete_batch(conn, cut, cfg.batch_size)
                finally:
                    batch_turn.release()
                deleted += n
                if n < cfg.batch_size: outcome = completed; break
                if wait(cfg.pause): outcome = stopped; break    # stop during the pause
        except Exception as exc:
            outcome = failed; error = type(exc).__name__
        finally:
            if postgres claimed: release_claim(conn)     # best effort; a broken connection is
                                                         # discarded by the pool, which ends the session
    if cut is None: cut = cutoff(clock(), cfg.retention_days)   # a failure before the start line
    log end_line(RunResult(outcome, deleted, cut, monotonic() - started, error))
```

- **`delete_batch`:** `DELETE FROM metrics WHERE id IN (SELECT id FROM metrics WHERE checked_at < :cutoff ORDER BY checked_at LIMIT :n FOR UPDATE SKIP LOCKED)`, built with SQLAlchemy Core (`select(...).with_for_update(skip_locked=True)`). On SQLite the `FOR UPDATE` clause isn't emitted. Strict `<` keeps a check exactly at the cutoff (RF-6). Only the `metrics` table is touched.
- **The claim:** `pg_try_advisory_lock(key)` on the same connection, with `key = lock_key("metrics-cleanup", <database name>)`, the existing 003d helper (a different name than the demo lock, so a different key). It is released with `pg_advisory_unlock(key)`. A dead process or a closed session releases it (RF-8). The connection must be a direct session; the pooler limitation is documented, as for 003d.
- **A failure before the start line** (the pool timeout, the claim query failing): the run still logs a failed end line, with the cutoff computed from the clock. The cutoff is a value, not a deletion, so the P1 exception holds.
- **Lock conflicts:** `SKIP LOCKED` means a batch never waits for rows that a service deletion's cascade or a reset holds. Those rows stay for the next run. That avoids deadlocks: the cleanup waits for no row lock while holding its own. A table-level lock wait (only possible with an explicit `LOCK TABLE` elsewhere) ends at the statement timeout (RF-11).

## 5. The worker (`retention_worker.py`)

```text
start_cleanup_worker():
    stop = Event(); thread = Thread(target=loop, name="metrics-cleanup", daemon=True); start
loop:
    while not stopped():                      # stopped() = stop.is_set() or runtime.stopping.is_set()
        try: run_cleanup(engine, cfg, clock=utc_now, monotonic=time.monotonic, stop=StopView)
        except Exception: logger.exception("Metrics cleanup crashed")   # never ends the loop (RF-11)
        if stop.wait(cfg.interval_s): break   # fixed delay: from the end of a run (RF-4)
stop_cleanup_worker(): stop.set()            # no join: the stop never waits (RF-12)
```

- **Placement (RF-7):** the worker is a thread of its own, outside the check scheduler's 10 workers and the demo scheduler's 2. Each run uses one pool connection for its whole duration, and nothing else.
- **Stop sources (RF-12):**
  - `runtime.stopping`, set by the chained stop-signal handler, which `app/main.py` now installs in both modes;
  - the lifespan shutdown;
  - the demo lock's lost callback, which `serve.py` registers before the heartbeat starts.

  `daemon=True` means the thread never keeps the process alive.

## 6. Start-up and shutdown order (RF-3, RF-12)

- **Demo mode on:**
  1. seed;
  2. run a due reset;
  3. `start_scheduler`, then `start_demo_jobs`;
  4. rate limits and the sweep;
  5. `wrap_stop_signals`;
  6. **`start_cleanup_worker()`**;
  7. `yield`.
- **Demo mode off:**
  1. `start_scheduler`;
  2. **`wrap_stop_signals()`** (new in this mode; it only sets `runtime.stopping` and chains the server's handler);
  3. **`start_cleanup_worker()`**;
  4. `yield`.
- **Shutdown:** **`stop_cleanup_worker()`** first, then the existing steps.

`start_cleanup_worker` returns immediately, and the first run happens on the thread, so serving never waits (RF-3).

## 7. The demo reset change (RF-10, 003c RF-8 amendment)

In `ResetCoordinator._reset`, right after `state = "running"`, the reset takes `retention.batch_turn` (blocking), before `gate.close()`, the drain and the timed transaction. It releases it in the existing `finally`.
- A cleanup batch in progress makes the reset wait for at most that batch. The statement timeout bounds the wait.
- `max_seconds` and the slot are unaffected: the slot was already computed in `check_due`, and the timer starts inside `run_reset_transaction`.
- While the reset holds `batch_turn`, the cleanup waits between batches (RF-10).
- With no cleanup running, the lock is free and the change has no effect, so 003c's tests stay valid.

## 8. Decisions

| # | Decision | Discarded alternative | Why |
|---|---|---|---|
| D1 | A daemon thread with an `Event.wait(interval)` loop | A job in the check scheduler, or a new APScheduler instance | A scheduler job would take one of the check workers (RF-7) and is subject to `misfire_grace_time`. APScheduler has no native fixed delay. A thread gives fixed delay, a clean stop and no shared workers. |
| D2 | A session advisory lock on the run's own pool connection | A dedicated psycopg2 connection (like 003d), or a lock table | One connection in total (RF-7). The session lock ends with the session when a process dies (RF-8). It needs no schema change. |
| D3 | `FOR UPDATE SKIP LOCKED` in the batch subquery | A plain batched delete | The cleanup never waits on rows held by a cascade or a reset, so it can't deadlock or delay them (RNF-3). Skipped rows go at the next run. |
| D4 | An in-process `batch_turn` lock shared with the reset | A database flag or a table lock | Demo mode is a single process (003d), so an in-process lock is exact and costs nothing. A database flag would need a migration. |
| D5 | Delete by `id IN (subquery ORDER BY checked_at LIMIT n)` | `ctid`-based deletes or id ranges | It uses the existing `checked_at` index (§0), works on SQLite too, and has a predictable batch size. |
| D6 | No new index | A composite `(service_id, checked_at)` index | The measured batch time is 8 ms with the existing index. The composite index would help only the status query, which is out of scope. |
| D7 | `wrap_stop_signals()` in demo-off mode too | Stopping only at lifespan shutdown in demo-off mode | RF-12 starts at the stop signal. uvicorn drains requests before the lifespan shutdown, and the handler only sets an event. |

## 9. RNF-7: cost on the public demo

- A run with nothing expired costs one claim query, one index probe that returns no rows, and the unlock: a few milliseconds, once an hour while awake.
- Neon is already awake while Render is, because of the 003d heartbeat. The cleanup adds no wake-ups and no measurable CU-hours.
- From day 31, each daily run deletes about one day of seed checks (5 × 288 = 1,440 rows).

## 10. Test strategy

**Written first (red, then green):**
- **`test_retention_rules.py`:**
  - the cutoff for aware and naive-rejecting inputs, and DST-free UTC arithmetic;
  - the budget at, below and above the interval;
  - `minimum_retention_days` for 3, 0 and -1;
  - `require_digits` for `"30"`, `"30.0"`, `" 30"`, `"+30"`, `"3_0"` and `"-1"`;
  - the exact start, end and skip lines for each outcome, including zero deleted and an error type.
- **Settings:**
  - defaults;
  - each bound;
  - digits-only;
  - the retention below `FAIL_THRESHOLD + 1` with the reason naming both;
  - a threshold of 30 with the default retention refused;
  - the pause rejecting `nan` and `inf`;
  - the `Invalid settings` output through `serve.main`.
- **`test_retention.py` (SQLite, injected clock and monotonic clock, `wait` stub):**
  - expired checks of active, paused, seeded and visitor services deleted;
  - newer checks kept, and services untouched;
  - batch count and pause calls;
  - completion on a short batch;
  - the budget gives "stopped early";
  - stop before a batch and during a pause gives "stopped";
  - `batch_turn` held by another thread makes the run wait, then proceed;
  - a failing connection gives a WARNING line with the type only, never the message (asserted absent);
  - a skipped run never happens on SQLite.
- **`test_retention_worker.py`:**
  - the start-up run happens on a daemon thread and `start_cleanup_worker` returns at once;
  - the next run starts one interval after the previous ended (fake `Event`);
  - an exception in a run doesn't stop the loop;
  - stopping through each source ends the loop;
  - with a run blocked on an `Event`, a real `BackgroundScheduler` interval job keeps firing on time (RF-7).
- **Lifespan, serve and reset:**
  - `start_cleanup_worker` is called after the last start-up step in both modes, and `stop_cleanup_worker` first at shutdown;
  - the lock-lost callbacks include it;
  - a reset waits for `batch_turn` held by a fake batch before closing the gate, and runs normally when it is free.

**PostgreSQL (`-m postgres`):**
- a check at the cutoff plus 1 µs is kept, and one at the cutoff minus 1 µs is deleted;
- the statement timeout: another connection holds `LOCK TABLE metrics IN ACCESS EXCLUSIVE MODE`, so the run fails after the timeout (1 s in the test) with the error type logged;
- two processes, or two engines, starting runs together: one runs and one logs the skip;
- the claim is released when the holder's backend is terminated, and the next run proceeds;
- **concurrency, 20 repetitions:** a cleanup run with batch size 100 alongside a service deletion (cascade), a `run_reset_transaction` on visitor data, and check inserts. The deletion, the reset and the inserts never raise; the cleanup's own outcome is completed, or failed with a lock error (RNF-3);
- `hours=8760` after a cleanup returns only stored checks, with `total` matching (RF-16).

**Unchanged:** the OpenAPI snapshot test (RF-14) and the existing status tests (RF-15).

**Measurement (T9, `tools/retention_bench.py`):**
1. Load the RNF-1 dataset into a scratch PostgreSQL 15 container.
2. Start a stub HTTP target and the app (`python -m app.serve`) with 10 services every 10 s.
3. Sample `/health` and `/api/v1/status` once a second: a 2-minute baseline, then through the start-up cleanup run.
4. Read the check gaps from the database and print p95s, the run duration and the batch count.

Its pure helpers (p95, gap analysis) get unit tests.

## 11. RF coverage

| RF / RNF | Plan sections |
|---|---|
| RF-1, RF-2 | §2, §3 |
| RF-3, RF-4 | §5, §6 |
| RF-5, RF-6 | §4 |
| RF-7 | §4, §5, D1, D2 |
| RF-8 | §4, D2 |
| RF-9 | §3, §4 |
| RF-10 | §4, §7, D4 |
| RF-11 | §4, §5, D3 |
| RF-12 | §5, §6, D7 |
| RF-13 | §3, §4 |
| RF-14, RF-15, RF-16 | §1 (no change), §10 |
| RF-17 | §1 (docs) |
| RNF-1, RNF-2 | §0, §10 (bench) |
| RNF-3 | D3, §10 |
| RNF-4 | §1 (conftest), §10 |
| RNF-5 | §3, §10 |
| RNF-6 | §0, D6 |
| RNF-7 | §9 |

## 12. Approvals needed

None of the sensitive areas are touched:
- no migration or schema change (D6);
- no new dependency;
- no Docker, compose or deploy configuration;
- no scheduler lifecycle change (the cleanup has its own thread; the check scheduler is untouched).

Code from earlier specs changes in three small places, all required by this spec:
- `demo_reset.py` takes `batch_turn` (the 003c amendment);
- `serve.py` registers one more lock-lost callback;
- `main.py` adds the worker and `wrap_stop_signals` in demo-off mode.
