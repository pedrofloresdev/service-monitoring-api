# 003c - Demo mode: periodic reset and notice — technical plan

Status: approved (2026-11-28, including §12: `demo_state` table via one additive migration; constitution "Approved exceptions" list; AGENTS.md `GET /` note)
Spec: `specs/003c-demo-reset/spec.md` (approved 2026-11-24; no open questions)
Base: branch `feature/003c-demo-reset`, from `master` at `f061373` (003a and 003d merged)

## 1. Pre-plan measurements (scratch only, no project files changed)

| Probe | Result | Consequence |
|---|---|---|
| uvicorn 0.42.0 `Server.shutdown` | Order on a stop signal: stop accepting, ask connections to finish, **wait for in-flight requests** (no timeout by default), then the lifespan shutdown | The lifespan shutdown comes too late to stop waiting writes. RF-13 needs a "stopping" flag set by the stop signal itself (D7) |
| uvicorn 0.42.0 `Server.capture_signals` | Installs its handlers with `signal.signal` in the main thread **before** the lifespan startup runs, and restores the previous ones afterwards | The lifespan (main thread) can wrap uvicorn's SIGTERM/SIGINT handlers: set `runtime.stopping`, then call uvicorn's handler. uvicorn restores its own saved handlers on exit, so nothing leaks (D7) |
| APScheduler 3.11.2 `IntervalTrigger(hours=24, start_date=next_slot, timezone=UTC)` | First fire time is exactly the next slot (`2026-11-29 00:00:00+00:00` for now = 15:00 on the 28th) | The slot job is an interval trigger starting at the next slot (§7.6) |
| APScheduler `BackgroundScheduler(job_defaults=..., executors=...)` | Accepts `misfire_grace_time`, `coalesce=True`, `max_instances=1` and its own thread pool | The demo jobs get their own scheduler: grace = poll interval, coalesced, 2 workers (RF-6, S5) |
| Starlette 1.10 / FastAPI 0.135.1 | A pure ASGI middleware can `await` without occupying a threadpool worker; sync routes run in the threadpool | The write gate is a pure ASGI middleware (not `BaseHTTPMiddleware`), so a waiting write costs no request worker (RF-7, S1) |
| `apply_seed_plan` (003a) | Returns every seeded id: created and adopted, including rows that were already seeded | A reset needs only the ids **created, adopted from another origin, or reactivated** for first checks (RF-5, S12). `apply_seed_plan` will return both lists (§3) |
| PostgreSQL 15.19 (verified 2026-11-28, scratch database, dropped) | `SET LOCAL statement_timeout = '1s'` and `SET LOCAL idle_in_transaction_session_timeout = '1s'` both read `1s` inside the transaction and revert to `0` in the next one. `pg_sleep(3)` fails after 1.0 s with `QueryCanceled`, SQLSTATE `57014`, "canceling statement due to statement timeout". A transaction idle for 2 s with a 1 s idle timeout: the next call raises `OperationalError: server closed the connection unexpectedly` (no SQLSTATE on the client) and the connection is closed. A metric insert for a service row that an open transaction has deleted **waits**, then fails with `ForeignKeyViolation`, SQLSTATE `23503`, right after that transaction commits (0.99 s in the probe). A `timestamptz` value reads back as an aware `datetime` in the **session's** time zone (here `-06:00`) | The reset uses both `SET LOCAL` statements at the start of its transaction (RF-8, S4). Reasons: `57014` → `statement timeout`; a closed connection during the reset → `stalled in transaction` (the idle timeout). The check job treats `23503` on commit as "service gone" (RF-10). Values read from `demo_state` always go through `as_utc` (§6) |

## 2. Approach

1. **Stored state:** a one-row table `demo_state(id = 1, last_completed_slot timestamptz NULL)`, added by one additive migration (RNF-2, §12).
2. **Pure rules** (`app/services/demo_reset_rules.py`, tests first) compute everything from the application's UTC clock: slots, the due check, clock-back detection, `next_reset_at` for each state and the notice text (RF-6, RF-11, RF-12).
3. **A coordinator** (`app/services/demo_reset.py`, `ResetCoordinator`) owns the in-memory state:
   - the last completed slot (loaded at startup, updated on every commit), the reset state and the retry time;
   - one `threading.Lock` so that at most one reset, or one clock-back replacement, runs at a time.
   
   `check_due(trigger)` is the single entry point for every trigger (startup, slot, poll, retry). It runs the reset of §7.2: close the gate, drain, one bounded transaction, a fresh lock check, commit, then reconcile schedules, notify 003b and open the gate. A failure rolls back, reconciles, opens the gate and schedules a retry.
4. **A write gate** (`app/services/demo_gate.py`), a pure ASGI middleware with a thread-safe core. It counts writes in progress so a reset can drain them, holds new writes asynchronously while closed (up to the write wait, at most N waiting) and answers `503` otherwise. It is installed always and passes everything through while demo mode is off. 003b adds its rate-limit middleware outside it later, so the rate check runs first (RF-7, S1).
5. **Schedules:** the check scheduler gains a `schedule_lock`. The request paths (`schedule_service`, `unschedule_service`) and a new `reconcile_schedules(first_check_ids)` take it in turns, and reconciliation reads the database only once it holds it (RF-5, S2).
6. **Demo jobs** run in their own `BackgroundScheduler` (`app/workers/demo_jobs.py`): a slot job, a poll job and a one-off retry job, all calling `coordinator.check_due`. The poll also retries a failed reconciliation (RF-5, RF-6, S5). 003d's `stop_demo_jobs` also stops this scheduler.
7. **Startup** (lifespan, demo mode on):
   1. check the marker;
   2. seed;
   3. build the coordinator and run `check_due("startup")` synchronously, with no reconciliation, because the scheduler is not running yet;
   4. start the check scheduler with the seeded ids plus the reset's first-check ids;
   5. start the demo jobs;
   6. wrap the stop-signal handlers (RF-2, RF-13).
8. **RF-10:** the check job confirms the service still exists in the same transaction before storing, and treats a foreign-key failure on insert as "service gone". Both cases log a warning and store nothing, in every mode.
9. **`GET /`:** while demo mode is on, it adds `demo_notice` and `next_reset_at`, computed from memory only (RF-12).

## 3. Files

| File | Change | Responsibility | RF |
|---|---|---|---|
| `migrations/versions/<rev>_add_demo_state.py` | create (via `alembic revision`) | Table `demo_state`: `id INTEGER PRIMARY KEY` with `CHECK (id = 1)` named `ck_demo_state_single_row`, and `last_completed_slot TIMESTAMP WITH TIME ZONE NULL`. The downgrade drops it. No data is inserted: the row is created by the first reset (an upsert) | RNF-2 |
| `app/db/models/demo_state.py` | create | `DemoState` ORM model matching the migration (so `tools.schema_check` stays green) | RNF-2 |
| `app/db/base.py` / `migrations/env.py` | modify | Import the new model so metadata and autogenerate see it | RNF-2 |
| `app/services/demo_reset_rules.py` | create | Pure functions (§6) | RF-6, RF-11, RF-12 |
| `app/core/demo_settings.py` | modify | `RawDemoSettings` gains the seven `DEMO_RESET_*` fields. New `ResetConfig` and `load_reset_config()`. `validate_demo_settings()` returns `(DemoConfig, LockConfig, ResetConfig)`, so 003d's start command reports 003c errors together with the rest | RF-1 |
| `app/services/demo_seeding.py` | modify | `apply_seed_plan` returns `SeedResult(seeded_ids, changed_ids)`: `changed_ids` are the rows created, adopted from another origin, or reactivated. `seed_at_startup` keeps returning every seeded id (003a RF-8 unchanged) | RF-4, RF-5 |
| `app/services/demo_reset.py` | create | `ResetCoordinator` (§4.3, §7.1–§7.5), `ResetFailed` / `ResetTimeout`, `run_reset_transaction(db, demo, slot, max_seconds, lock_check, clock)` (§7.3), `load_last_completed_slot(session_factory)`, and the module global `coordinator: ResetCoordinator \| None`. It has an `on_committed` callback list, which 003b registers into | RF-2, RF-4 to RF-9, RF-11, RF-13 |
| `app/services/demo_gate.py` | create | `WriteGate` (a thread-safe core: `close`, `open`, `drain(timeout)`, `async admit()`, `release()`), plus `DemoWriteGateMiddleware` (pure ASGI). `WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}`. Passes everything through when `demo_reset.coordinator is None` | RF-7, RF-13 |
| `app/workers/scheduler.py` | modify | `schedule_lock = threading.RLock()` taken by `schedule_service`, `unschedule_service` and `reconcile_schedules(first_check_ids)`. Reconciliation adds missing jobs, re-adds jobs whose interval differs, removes jobs of deleted or inactive services, leaves correct ones untouched, then schedules the first checks | RF-5, S2 |
| `app/workers/demo_jobs.py` | create | `demo_scheduler` (its own `BackgroundScheduler`: 2 workers, `misfire_grace_time` = poll seconds, `coalesce=True`, `max_instances=1`), `start_demo_jobs(coordinator)`, `schedule_retry(at)`, `stop_demo_jobs()` | RF-6, RF-9 |
| `app/serve.py` | modify | `stop_demo_jobs` (lock lost, 003d RF-7) also calls `app.workers.demo_jobs.stop_demo_jobs()` | RF-6, 003d RF-7 |
| `app/core/runtime.py` | modify | `stopping: threading.Event`, and `wrap_stop_signals()`, which is called from the lifespan in the main thread and chains to uvicorn's handlers | RF-13 |
| `app/main.py` | modify | Lifespan steps in the RF-2 order (§7.1); add `DemoWriteGateMiddleware`; `root()` adds the two notice fields while demo mode is on; shutdown stops the demo jobs and the check scheduler | RF-2, RF-7, RF-12, RF-14 |
| `app/services/monitor.py` | modify | `check_service_by_id`: re-checks that the service exists inside the storing transaction, and catches the foreign-key `IntegrityError` on commit. Both log a WARNING (`Service %d no longer exists; check result not stored`) and store nothing | RF-10, RNF-1 |
| `tools/reset_benchmark.py` | create | Builds a maximum-size demo (20 visitor services × 288 checks, plus seeds with history) on a temporary PostgreSQL database and times one reset. Run by hand for RNF-3; it is not a test | RNF-3 |
| `.env.example` | modify | The seven `DEMO_RESET_*` settings, commented | RF-1, RF-15 |
| `docs/architecture.md` | modify | New §9 "Periodic reset (spec 003c)": settings, the slot formula with drift and Thursday examples, states, catch-up, poll, retry, the bounds (under 2× the maximum), the gate (503, waiting limit, 003b counting), RF-10, clock back, the notice, the startup time, first start and re-enable behaviour, and the principle 1 exception. §7 and §8 get pointers. The trade-offs move to §10 | RF-15 |
| `docs/SPEC.md`, `README.md` | modify | A scope line; the README "Running a public demo" section gains a "Periodic reset" summary, the settings and an updated warning (only 003b still missing) | RF-15 |
| `docs/constitution.md` | modify | A new "Approved exceptions" list pointing to spec 001 (deletion of legacy metrics with NULL `checked_at`) and spec 003c (demo reset). No principle text changes | RF-15 |
| `AGENTS.md` | modify | One line under Conventions: `GET /` is the one response without a schema, by decision of spec 000 | RF-15 |
| `tests/test_demo_reset_rules.py` | create | Pure-function tests, written first | RF-6, RF-11, RF-12 |
| `tests/test_demo_settings.py` | modify | Reset settings: defaults, ranges, anchor format, combined errors | RF-1 |
| `tests/test_demo_reset.py` | create | Coordinator and reset transaction on SQLite, with an injected clock, gate, lock check and reconciler | RF-4 to RF-9, RF-11, RF-13 |
| `tests/test_demo_gate.py` | create | Gate core and middleware, with an injected waiter (no real waiting) | RF-7, RF-13 |
| `tests/test_schedule_reconcile.py` | create | `reconcile_schedules` against a real `BackgroundScheduler` (RNF-6) | RF-5, RF-9 |
| `tests/test_demo_startup.py` | modify | The RF-2 order, the notice on `GET /` in each state and its absence with demo mode off, demo jobs started | RF-2, RF-12, RF-14 |
| `tests/test_monitor.py` | modify | RF-10: service deleted before storing (warning, nothing stored); foreign-key error path | RF-10 |
| `tests/postgres/test_demo_reset.py` | create | Atomicity with the slot in the same commit, the statement timeout and the elapsed-time rollback, the idle-in-transaction stall, RF-10 with a check in flight, time-zone-aware slot storage | RNF-5 |

## 4. Configuration and state

### 4.1 Settings (read only while demo mode is on; strict decimal integers as in 003a)

| Variable | Default | Valid | Field |
|---|---|---|---|
| `DEMO_RESET_INTERVAL_HOURS` | 24 | 1–168 | `interval_hours` |
| `DEMO_RESET_ANCHOR` | `00:00` | exactly `HH:MM`, 00–23 and 00–59 (`^([01][0-9]\|2[0-3]):[0-5][0-9]$`), else `DEMO_RESET_ANCHOR: must be a UTC time of day written as HH:MM` | `anchor` (minutes after midnight) |
| `DEMO_RESET_POLL_SECONDS` | 60 | 10–3600 | `poll_seconds` |
| `DEMO_RESET_RETRY_MINUTES` | 10 | 1–1440 | `retry_minutes` |
| `DEMO_RESET_MAX_SECONDS` | 30 | 1–600 | `max_seconds` |
| `DEMO_RESET_WRITE_WAIT_SECONDS` | 5 | 1–60 | `write_wait_seconds` |
| `DEMO_RESET_MAX_WAITING_WRITES` | 10 | 1–100 | `max_waiting_writes` |

### 4.2 Stored state (RNF-2)

`demo_state`: at most one row (`id = 1`). `last_completed_slot` is a timezone-aware UTC instant, or no row / NULL = empty. It is written only inside the reset transaction (§7.3) and by the clock-back replacement (§7.5). SQLite returns naive values, so they are read as UTC (`as_utc`, §6).

### 4.3 In-memory state (`ResetCoordinator`)

| Field | Meaning |
|---|---|
| `last_slot: datetime \| None` | Loaded at startup, updated after every commit and every clock-back replacement |
| `state: Literal["idle", "running", "retry_pending"]` | "Due" is derived: idle and `is_due(last_slot, current_slot(now))` |
| `retry_at: datetime \| None` | Set while `retry_pending` |
| `reconcile_pending: bool` | A reconciliation failed; the poll retries it |
| `_turn: threading.Lock` | One reset or one clock-back replacement at a time (RF-6, S7) |

Collaborators, all injected: `clock() -> datetime` (aware UTC), `session_factory`, `demo: DemoConfig`, `config: ResetConfig`, `gate`, `lock_check` (default `runtime.demo_lock_is_held`), `reconcile(first_check_ids)` (default `scheduler.reconcile_schedules`), `schedule_retry(at)`, and the `on_committed` callbacks.

## 5. Responses and messages (exact)

| Situation | Response / log |
|---|---|
| Write while the gate is closed and `max_waiting_writes` are already waiting, or the write wait ends with the gate still closed, or the process is stopping | `503`, header `Retry-After: <write_wait_seconds>`, body `{"detail": "Demo reset in progress. Retry in a few seconds."}`. Not processed |
| `GET /`, demo mode on | Existing fields plus `"demo_notice": "Demo data resets every 24 hours."` (`... every 1 hour.` when N = 1) and `"next_reset_at": "2026-11-29T00:00:00Z"` |
| Reset committed | INFO `Demo reset completed for slot <iso>: <v> visitor service(s) and <m> check(s) deleted; seeds: <c> created, <a> adopted` |
| Reset failed | ERROR `Demo reset for slot <iso> failed (<reason>); retrying at <iso>`, where `<reason>` is `writes still in progress after <n> s`, `statement timeout`, `exceeded <n> s`, `stalled in transaction`, `demo lock not confirmed`, or the error class |
| Reconciliation failed | ERROR `Schedule reconciliation failed; retrying at every poll` |
| Clock moved back | WARNING `Last completed demo reset slot <iso> is later than now; replacing it with <iso> without resetting` |
| Check result for a deleted service | WARNING `Service <id> no longer exists; check result not stored` |

## 6. Pure logic functions (`app/services/demo_reset_rules.py`)

| Function | Signature | Rule |
|---|---|---|
| `parse_anchor` | `(raw: str \| None) -> int` | Unset → 0. Strict `HH:MM` → minutes; raises `ValueError` with the §4.1 text |
| `as_utc` | `(value: datetime) -> datetime` | A naive value becomes UTC; an aware value is converted to UTC |
| `current_slot` | `(now, anchor_minutes, interval_hours) -> datetime` | `A = epoch + anchor`, `I = hours`; `A + floor((now − A) / I) × I`. Works for `now < A` (negative k) |
| `next_slot` | `(now, anchor_minutes, interval_hours) -> datetime` | `current_slot + I` (strictly after now, even when now is exactly on a slot) |
| `is_due` | `(last: datetime \| None, current: datetime) -> bool` | `last is None or last < current` |
| `clock_moved_back` | `(last: datetime \| None, now: datetime) -> bool` | `last is not None and last > now` |
| `ceil_second` | `(value: datetime) -> datetime` | Rounded up to the next whole second when there are microseconds |
| `next_reset_at` | `(now, last, state, retry_at, anchor, interval) -> datetime` | `retry_pending` → `retry_at`. `running`, or idle and due → `now`. Otherwise `next_slot(now)`. Always passed through `ceil_second` |
| `format_utc` | `(value: datetime) -> str` | `YYYY-MM-DDTHH:MM:SSZ` |
| `demo_notice` | `(interval_hours: int) -> str` | `Demo data resets every 1 hour.` / `... every N hours.` |
| `is_write` | `(method: str) -> bool` | `method.upper() in {"POST", "PUT", "PATCH", "DELETE"}` |

## 7. Algorithms (pseudocode)

### 7.1 Startup (RF-2) and shutdown (RF-13, RF-14)
```
lifespan:
  if settings.demo_mode:
      check marker (003d RF-2)                                   # step 1
      demo = load_demo_config(); reset_cfg = load_reset_config()
      validate_seed_urls(demo); seeded = seed_at_startup(demo)   # step 2, one transaction
      demo_settings.demo_config = demo
      gate.bind_loop(asyncio.get_running_loop())
      demo_reset.coordinator = c = ResetCoordinator(..., last_slot=load_last_completed_slot())
      result = c.check_due("startup", reconcile=False)          # step 3: failure -> retry scheduled, continue
      start_scheduler(first_check_ids=seeded ∪ result.first_check_ids)  # step 4 = reconciliation
      start_demo_jobs(c)                                        # step 5: slot, poll, pending retry
      runtime.wrap_stop_signals()                               # RF-13
  else:
      start_scheduler()                                         # RF-14: no coordinator, gate passes through
  yield
  stop_demo_jobs(); stop_scheduler()
```
Startup time with the defaults is lock wait + migrations + one resolution timeout + under 2 × `max_seconds` (RF-3). The drain takes no time, because no write has been admitted yet.

### 7.2 Due check and reset (RF-4 to RF-6, RF-9, RF-11)
```
check_due(trigger, reconcile=True) -> Outcome:
  if trigger in ("slot", "poll") and reconcile_pending: try_reconcile([])
  if not _turn.acquire(blocking=False): return nothing         # a reset is running
  try:
    now = clock()
    if clock_moved_back(last_slot, now): replace_slot(current_slot(now)); return nothing   # §7.5
    if state == "retry_pending" and trigger != "retry": return nothing   # the retry decides
    if not is_due(last_slot, current_slot(now)): state = "idle"; return nothing
    slot = current_slot(now)                                    # fixed at start (N5)
    state = "running"
    gate.close()
    try:
      if not gate.drain(config.write_wait_seconds): raise ResetFailed("writes still in progress ...")
      with session_factory() as db:
        counts, first_ids = run_reset_transaction(db, demo, slot, config.max_seconds, lock_check, monotonic)  # commits
      last_slot = slot; state = "idle"; retry_at = None
      for cb in on_committed: cb()                              # 003b: clear attribution (in memory)
      ok = True
    except Exception as exc:
      log ERROR; state = "retry_pending"; retry_at = now + retry; schedule_retry(retry_at); ok = False; first_ids = []
    finally:
      if reconcile: try_reconcile(first_ids)                    # success and failure (RF-5, RF-9)
      gate.open()
    return Outcome(ok, first_ids)
  finally: _turn.release()

try_reconcile(first_ids):
  try: reconcile(first_ids); reconcile_pending = False
  except Exception: log ERROR; reconcile_pending = True        # the gate opens anyway; the poll retries
```
- **Notification order (RF-5):** the 003b notification happens only after a commit, and before the gate opens.
- **One reset for several missed slots:** they all lead to one `current_slot`, so there is a single reset.
- **A slot passing during a reset:** the reset stores the slot it fixed at the start. The next poll or slot sees the newer slot and runs one more reset.
- **Retry:** the retry job calls `check_due("retry")`. If a reset is no longer due, the state goes back to idle; if it is still due and fails again, the next retry is scheduled (RF-9).

### 7.3 The reset transaction (RF-4, RF-8)
```
run_reset_transaction(db, demo, slot, max_seconds, lock_check, monotonic):
  started = None
  def step(fn):                                                 # elapsed check between statements
      nonlocal started
      if started is None: started = monotonic()
      elif monotonic() - started > max_seconds: raise ResetTimeout(f"exceeded {max_seconds} s")
      return fn()
  if postgresql:
      step(SET LOCAL statement_timeout = '<max>s')
      step(SET LOCAL idle_in_transaction_session_timeout = '<max>s')
  ids = step(SELECT id FROM services WHERE origin = 'visitor')
  m = step(DELETE FROM metrics WHERE service_id IN ids)         # explicit, not the cascade
  v = step(DELETE FROM services WHERE id IN ids)
  seed = step(apply_seed_plan(db, demo))                        # 003a RF-5; flush, no commit
  step(upsert demo_state(id=1).last_completed_slot = slot)
  step(check elapsed one last time)
  if not lock_check(): rollback; raise ResetFailed("demo lock not confirmed")   # 003d RF-7a, just before commit
  db.commit()                                                   # data + slot together, or neither
  return counts(m, v, seed), seed.changed_ids
```
- **Timeouts:** a statement over the limit raises `QueryCanceled` (SQLSTATE 57014), reported as `statement timeout`. A stall ended by the idle-in-transaction timeout surfaces as a closed connection, reported as `stalled in transaction`. Any error rolls back (the session closes).
- **The bound:** each statement takes under `max_seconds`, and nothing new starts after `max_seconds`, so the database is held for under 2 × `max_seconds` (RF-8). The idle-in-transaction timeout also rolls back a stall between statements on the server side, even if the process hangs.
- **No other interruption:** nothing else interrupts a reset. 003d's exit on lock loss closes the connection, and PostgreSQL rolls back.

### 7.4 Schedule reconciliation (RF-5, S2)
```
reconcile_schedules(first_check_ids):
  with schedule_lock:                                           # takes turns with request schedule changes
    with SessionLocal() as db: active = {id: interval for active services}   # read after the turn starts
    jobs = {id: job for job in scheduler.get_jobs() if job.id matches service_<id>}
    for id, interval in active: if id not in jobs or jobs[id].trigger.interval != timedelta(seconds=interval): schedule (replace)
    for id in jobs - active: remove
    for id in first_check_ids: schedule_first_check(id)
```
Correct jobs are not touched, so their timers don't restart. `schedule_service` and `unschedule_service` take the same lock, so a request's change made after reconciliation's read can't be undone by it.

### 7.5 Clock moved back (RF-11)
It runs inside `check_due` under `_turn`: log a WARNING, then in its own short transaction upsert `last_completed_slot = current_slot(now)`, set it in memory, and run no reset.

### 7.6 Demo jobs (RF-6)
```
demo_scheduler = BackgroundScheduler(executors={"default": ThreadPool(2)},
                                     job_defaults={misfire_grace_time: poll_seconds, coalesce: True, max_instances: 1},
                                     timezone=UTC)
start_demo_jobs(c):
  add_job(c.check_due, IntervalTrigger(hours=I, start_date=next_slot(now), timezone=UTC), args=["slot"], id="demo_reset_slot")
  add_job(c.check_due, IntervalTrigger(seconds=poll), args=["poll"], id="demo_reset_poll")
  if c.retry_at: schedule_retry(c.retry_at)
  demo_scheduler.start()
schedule_retry(at): add_job(c.check_due, DateTrigger(at), args=["retry"], id="demo_reset_retry", replace_existing=True)
```
- **Late runs:** a run up to one poll interval late still runs, and several late runs collapse into one.
- **Missed slots:** a slot missed while paused is caught by the poll within one poll interval.
- **Busy check workers:** they can't delay these jobs, because the scheduler is separate.

### 7.7 Write gate (RF-7, RF-13)
```
WriteGate (thread-safe; _lock guards closed, in_progress, waiting):
  close(): closed = True; loop.call_soon_threadsafe(opened.clear)
  open():  closed = False; loop.call_soon_threadsafe(opened.set)
  drain(timeout) -> bool: with condition: return wait_for(in_progress == 0, timeout)
  async admit() -> bool:
    with _lock: if runtime.stopping: return False
                if not closed: in_progress += 1; return True
                if waiting >= max_waiting: return False
                waiting += 1
    try:
      deadline = write_wait
      while await waiter(opened, remaining):                    # injected; default asyncio.wait_for(opened.wait())
        with _lock: if stopping: return False
                    if not closed: in_progress += 1; return True
      return False
    finally: with _lock: waiting -= 1
  release(): with condition: in_progress -= 1; notify_all()

DemoWriteGateMiddleware(app)(scope, receive, send):
  if scope.type != "http" or not is_write(scope.method) or demo_reset.coordinator is None: await app(...)
  elif not await gate.admit(): await send 503 (Retry-After, JSON body)
  else: try: await app(...) finally: gate.release()             # "in progress" until the response is produced
```
- **Placement:** the middleware is added in `app/main.py`. 003b's rate-limit middleware will be added after it, which makes it the outer one, so a `429` is never held.
- **No worker used:** waiting happens on the event loop, so a waiting write occupies no threadpool worker.
- **Stop during a reset:** `runtime.stopping` is set by the wrapped stop signal. From then on, waiting writes get `503` and are not processed (RF-13). The reset thread is a daemon thread in a scheduler that is shut down with `wait=False`, so the process never waits for a reset. When the process ends, PostgreSQL rolls the transaction back and no slot is stored.

### 7.8 Check result for a deleted service (RF-10)
```
check_service_by_id(id):
  service = active service or return
  result = check_service(service)                               # network, outside any lock
  if db.get(Service, id, populate_existing) is None: warn; return        # SQLite and the common case
  db.add(Metric(...)); try commit
  except IntegrityError as exc: rollback; if FK violation: warn; return; else log error (as today)
```

## 8. Rendering / UI behavior
- `GET /` (demo mode on) adds `demo_notice` and `next_reset_at` from memory and never queries the database (RF-12). With demo mode off the response is unchanged (RF-14). `GET /` keeps `response_model=None`, so the OpenAPI snapshot stays identical (RNF-1).
- Writes during a reset: a wait of up to the write wait, then normal processing or the `503` of §5.
- No other response changes.

## 9. Technical decisions

| ID | Decision | Discarded alternative | Why |
|---|---|---|---|
| D1 | A one-row `demo_state` table with a `CHECK (id = 1)` | A key-value settings table; a file on disk | A typed column holds a timezone-aware value, the check prevents a second row, and the table can be written in the reset's own transaction (atomic with the data, RF-4) |
| D2 | The coordinator's `check_due` is the only entry point for every trigger, guarded by a non-blocking lock | Separate code paths per trigger | "At most one reset", "a slot during a reset starts nothing" and "clock-back takes turns" all follow from one lock and one function |
| D3 | `SET LOCAL statement_timeout` + `SET LOCAL idle_in_transaction_session_timeout` + an elapsed-time check between statements | A watchdog thread cancelling the backend (`pg_cancel_backend`) | Spec N1/S4: database-enforced limits work even if the process hangs; the honest bound is under 2× the maximum. PostgreSQL 15 has no `transaction_timeout` |
| D4 | A pure ASGI middleware with a thread-safe core and an `asyncio.Event` set through `call_soon_threadsafe` | `BaseHTTPMiddleware`; a FastAPI dependency | A dependency runs after routing and, for sync routes, inside a worker thread. `BaseHTTPMiddleware` wraps the response in ways that complicate the "in progress" accounting. Pure ASGI waits on the event loop without a worker (S1) |
| D5 | A schedule lock shared by the request paths and reconciliation, with reconciliation reading the database inside it | Pausing the scheduler during reconciliation | It guarantees that reconciliation never undoes a newer request change (S2) and leaves correct jobs alone (timers keep running) |
| D6 | A separate `BackgroundScheduler` for the demo jobs | Adding them to the check scheduler | Busy check workers (10 slow checks) would delay or skip them; their own executor and misfire settings satisfy RF-6 and S5 without touching the check jobs (RNF-1) |
| D7 | `runtime.stopping`, set by wrapping uvicorn's stop handlers from the lifespan | Waiting for the lifespan shutdown; replacing `uvicorn.run` with a hand-built `Server` | uvicorn drains in-flight requests before the lifespan shutdown (§1), so waiting writes would be processed if a reset committed meanwhile. Wrapping keeps uvicorn's behaviour and its handler restore intact |
| D8 | `apply_seed_plan` returns `SeedResult(seeded_ids, changed_ids)` | Computing changes in the coordinator | The seeding code already knows which rows it created, adopted from another origin, or reactivated (S12) |
| D9 | RF-10 checks existence in the storing transaction **and** catches the foreign-key error | Only one of them | The existence check covers SQLite (no FK enforcement in tests) and the common case. The FK catch covers the PostgreSQL race where the reset deletes the row between the check and the commit |
| D10 | A benchmark script in `tools/` | A `postgres` test with a timing assertion | RNF-3 says it is measured, not a CI gate. A script is reproducible without making CI timing-sensitive |
| D11 | The gate is always installed, passing through while demo mode is off | Installing it only when demo mode is on | The app object is built at import time, before tests switch demo mode. With no coordinator the pass-through is a single attribute check, so demo mode off is unchanged (RNF-1) |

## 10. Test strategy

Tests are written first for the rules, the gate core and the coordinator. Time-based behaviour uses an injected clock (an aware UTC `datetime`) and injected waiters, never real waiting (RNF-4). The schedules use a real `BackgroundScheduler` (RNF-6).

| Req | Default suite (SQLite) | PostgreSQL (`postgres`) |
|---|---|---|
| RF-1 | `test_demo_settings.py`: defaults, each range, the anchor (`00:00`, `23:59`, `24:00`, `7:00`, `07:0`, `07:00 `), and one combined error with 003a and 003d errors; `test_serve.py`: the start command reports 003c errors | — |
| RF-2 | `test_demo_startup.py` with recording fakes: marker → seed → due reset → scheduler start (first checks = seeded ∪ reset changes) → demo jobs. A failing startup reset still starts; seeding happens before the catch-up reset, so an adopted visitor service keeps its history | — |
| RF-3 | Docs (architecture §9); 003d's healthcheck sum is unchanged | — |
| RF-4 | `test_demo_reset.py`: visitor services and their metrics are deleted; seeded and ordinary services and their metrics are kept; seeds are corrected; the slot is stored; the slot is fixed at start (the clock moves during the reset and the stored slot is the earlier one); drain timeout → failed and the gate reopened; lock not confirmed → rolled back | `test_reset_is_atomic_with_the_slot` (a failure injected after the deletes leaves data and slot unchanged) |
| RF-5 | `test_demo_reset.py`: order commit → reconcile → `on_committed` → gate open; a failed reconciliation → error logged, gate open, `reconcile_pending`, retried by the next poll. `test_schedule_reconcile.py` (real scheduler): missing job added, wrong interval fixed, deleted or inactive job removed, a correct job untouched (same `next_run_time`), first checks for changed seeds, the turn with a concurrent `schedule_service` | — |
| RF-6 | `test_demo_reset.py` with a fake clock: first start (empty slot), after downtime, at a slot, poll after a missed slot, several missed slots → one reset, a slot during a running reset → nothing, retry pending → slot and poll do nothing. `test_demo_jobs.py`: job configuration (separate scheduler, grace = poll, coalesce, max_instances 1); a demo job still runs while 10 slow check jobs occupy the check scheduler (real schedulers, short intervals) | — |
| RF-7 | `test_demo_gate.py`: open → passes; closed → waits and proceeds once opened (checks after the reset); waiter times out → 503 with `Retry-After` and the body; waiting limit reached → 503 at once; non-writes pass while closed; in-progress counting and drain; a 429 from an outer stand-in middleware is never held | — |
| RF-8 | `test_demo_reset.py`: an elapsed time over the maximum between statements → rollback, failed | `test_statement_timeout_rolls_back` (max 1 s, a `pg_sleep(2)` step injected), `test_idle_in_transaction_stall_rolls_back` |
| RF-9 | `test_demo_reset.py`: failure → database unchanged, `retry_pending`, retry scheduled at now + delay, a retry that is still due runs, a failing retry schedules another; reconciliation also runs after a failure (real scheduler) | — |
| RF-10 | `test_monitor.py`: the service is deleted between the check and storing → warning, no metric; demo mode off as well | `test_check_in_flight_during_reset_stores_nothing` (the insert waits for the reset, then FK → warning) |
| RF-11 | `test_demo_reset.py`: stored slot later than now → warning, replaced by the current slot, no reset, takes turns with a running reset | `test_slot_is_stored_timezone_aware` |
| RF-12 | `test_demo_reset_rules.py`: `next_reset_at` in each state, second rounding, `1 hour`/`N hours`. `test_demo_startup.py`: `GET /` fields in idle, due, running and retry-pending states, no DB query (session factory that raises), absent with demo mode off; OpenAPI snapshot unchanged | — |
| RF-13 | `test_demo_gate.py`: `runtime.stopping` → waiting writes get 503 and are not processed. `test_demo_reset.py`: shutdown doesn't wait for a running reset (the scheduler is shut down with `wait=False`) | Covered by atomicity: an uncommitted transaction leaves no slot |
| RF-14 | `test_demo_startup.py`: demo mode off → no coordinator, no demo jobs, no notice, writes pass the gate untouched, stored slot kept | — |
| RF-15 | Docs checked by `/sdd-validate`; the `.env.example` test | — |
| RNF-1 | The full existing suite and the OpenAPI snapshot | — |
| RNF-2 | `tools.schema_check`; `tests/postgres/test_demo_state_migration.py` (upgrade, single-row check, downgrade) | yes |
| RNF-3 | `python -m tools.reset_benchmark` with Docker, recorded in validation.md | manual |

## 11. Risks

| Risk | Mitigation |
|---|---|
| PostgreSQL facts in §1 | Verified on PostgreSQL 15.19 before approval (§1); one detail changed the plan: an idle-in-transaction stall surfaces as a closed connection, not a SQLSTATE, and is reported as `stalled in transaction` |
| Wrapping uvicorn's signal handlers relies on uvicorn's current behaviour (handlers installed before the lifespan) | Verified in §1 for 0.42.0, which is pinned in `requirements.txt`. A test asserts the wrapper calls the previous handler; the manual compose run checks `docker stop` during a held write |
| `asyncio.Event` touched from the reset thread | Only via `loop.call_soon_threadsafe`; the counters are guarded by a `threading.Lock`; waiters re-check the state under the lock after every wake-up |
| A reconciliation failing repeatedly | Logged at every poll; checks of correct jobs keep running; the gate never stays closed (N10) |
| `apply_seed_plan` change affecting 003a startup | `seed_at_startup` keeps returning every seeded id; the 003a tests stay unchanged |
| Read requests during a reset may see a mix | Accepted in the spec (edge cases) |

## 12. Approvals needed
1. **Schema change:** a new table `demo_state` (`id` primary key with `CHECK (id = 1)`, `last_completed_slot TIMESTAMPTZ NULL`) through one additive Alembic revision (RNF-2, constitution principle 5).
2. **Constitution:** add an "Approved exceptions" list to `docs/constitution.md`, pointing to specs 001 and 003c, with no principle text changed. Already approved on 2026-11-24, as quoted in the spec; listed here because it edits the constitution file.
3. **AGENTS.md:** one added line noting that `GET /` has no response schema by decision of spec 000 (RF-15).

No new dependency, no Docker change (003d's 180 s start period already includes 003c's bounds), no file deletion.

## 13. RF coverage matrix

| Req | Plan sections |
|---|---|
| RF-1 | §3 `demo_settings.py`, §4.1 |
| RF-2 | §2.7, §3 `main.py`, §7.1 |
| RF-3 | §7.1 note, §3 docs |
| RF-4 | §3 `demo_reset.py`, `demo_seeding.py`, §7.2, §7.3, D1, D8 |
| RF-5 | §3 `scheduler.py`, §7.2, §7.4, D5 |
| RF-6 | §3 `demo_jobs.py`, §6, §7.2, §7.6, D2, D6 |
| RF-7 | §3 `demo_gate.py`, §5, §7.7, D4, D11 |
| RF-8 | §7.3, D3 |
| RF-9 | §5, §7.2 |
| RF-10 | §3 `monitor.py`, §5, §7.8, D9 |
| RF-11 | §6 `clock_moved_back`, `as_utc`, §7.5 |
| RF-12 | §5, §6 `next_reset_at`, `demo_notice`, §8 |
| RF-13 | §3 `runtime.py`, §7.1, §7.7, D7 |
| RF-14 | §7.1 else-branch, D11 |
| RF-15 | §3 docs rows, §12 |
| RNF-1 | §7.8, D11, §10 |
| RNF-2 | §3 migration and model, §4.2, §12 |
| RNF-3 | §3 `tools/reset_benchmark.py`, D10 |
| RNF-4 | §4.3 injected clock, §7.7 injected waiter, §10 |
| RNF-5 | §3 PostgreSQL tests, §10 |
| RNF-6 | §10 `test_schedule_reconcile.py` |
| RNF-7 | §10 (existing gates) |
| RNF-8 | §10 (each listed item mapped to a test) |
