# Spec 005 - Metrics retention

Status: draft

## Context and goal

Every check the API runs is stored as a metric, and nothing is ever deleted. The metrics table grows without bound:
- a service checked every 60 s adds 1,440 checks a day, about 525,000 a year;
- the public demo stores about 0.3 MB a day while awake (spec 004, plan §5), on a free database with a fixed storage limit.

Over time this costs storage and makes queries over a service's history slower.

Goal: keep only the checks from a configurable recent period, and delete older ones automatically. The stored checks then stay bounded by the number of services, their check intervals, and the period plus about two cleanup intervals, as long as cleanup runs complete (RF-13 reports when one doesn't).

Owner decisions (2026-11-30) that shape this spec:
- **Deleting by age is an approved exception to constitution principle 1** (below). The principle itself is unchanged.
- **The period is always on.** The default is 30 days, configurable in whole days up to 3650. There is no "keep forever" value. The shortest allowed period is `FAIL_THRESHOLD` + 1 days, 4 with the default threshold (clarify pass 2). A service's check interval is at most one day, so while the application runs, an active service keeps at least `FAIL_THRESHOLD` checks, apart from its start-up and restarts. UP/DOWN and its presence in the aggregated status then work as today.
- **The cleanup runs at start-up, then periodically.** The default interval is one hour, configurable. It deletes in batches, so requests and checks keep working, and a failure only waits for the next run.
- **Strictly by age.** Every check older than the period is deleted, with no exception for a service's latest checks.
- **Visible only in the logs.** Each run logs what it deleted. The API and its schema document don't change. The same rule applies to every service, and to the public demo with the default settings.
- **Derived figures aren't a principle 1 violation** (clarify pass 1, items 42 and 43). The figures are computed from the real checks that exist, and nothing is invented or altered. This covers two effects:
  - the average response time in the aggregated status covers only the retained checks;
  - a service whose checks have all expired is missing from the aggregated status until its next check, as a service with no checks is today.

  The README states both. The exception below stays limited to deleting expired checks.

Clarify passes 1 (51 items) and 2 (37 items) were resolved on 2026-11-30. Its answers are written into the requirements below.

## Owner-approved exception to constitution principle 1

Principle 1 says a metric is never fabricated, dropped or silently altered. The owner approves this exception (2026-11-30), limited to what this spec describes:
- the automatic deletion of stored checks whose check time is older than the configured retention period;
- nothing else is deleted: no service, and no check inside the period;
- no deletion is silent:
  - every cleanup run logs its cutoff when it starts, before deleting anything (RF-13);
  - it logs the number it deleted when it ends, whatever the outcome;
  - if the process exits during a run, the end line may be missing. That happens when it is killed, when it loses the demo lock, or on a graceful stop that exits before the batch in progress ends (RF-12). The start line still records the rule that was applied: checks before that cutoff may have been deleted.

The exception is added to the constitution's "Approved exceptions" list when this spec is approved.

## Users

- **Operators** (anyone running the API, including the owner on the public demo) want storage to stay bounded without manual database work.
- **API clients** read status and metrics. They need to know that history covers only the retention period.

## User stories

- As an operator, I set the retention period once, and the database stops growing beyond what that period needs, without my intervention.
- As an operator, I read in the logs when each cleanup ran, how many checks it removed and up to what time.
- As an API client, `GET /api/v1/status` and the metrics endpoint keep working while a cleanup runs, and I can read the stored checks of the retention period.

## Definitions

- **Check:** one stored metric. Its check time is set when it is stored and is never empty.
- **Retention period:** the `METRICS_RETENTION_DAYS` setting, in whole days. One day is 24 hours.
- **Cutoff:** the application's current time in UTC when a cleanup run starts, minus the retention period. It is fixed for the whole run.
- **Expired check:** a check whose check time is strictly earlier than the cutoff. A check exactly at the cutoff is kept.
- **Skipped run:** a due run that finds another process's run active (RF-8). It deletes nothing and logs only its skip line, with no start line. It counts as ended when it is skipped, for RF-4's timing.
- **Cleanup run:** one pass that deletes expired checks in batches. It ends when a batch deletes fewer than the batch size, it reaches its time budget (RF-9), a batch fails, or the application stops.
- **Batch:** one deletion of at most the batch size of expired checks, committed on its own.

## Functional requirements

Settings:
- **RF-1:** THE SYSTEM SHALL read these settings, always, whether demo mode is on or off, once at start-up. A change takes effect at the next start.

  | Setting | Meaning | Default | Allowed values |
  |---|---|---|---|
  | `METRICS_RETENTION_DAYS` | retention period | 30 | whole number, `FAIL_THRESHOLD` + 1 to 3650 |
  | `METRICS_CLEANUP_INTERVAL_MINUTES` | time from the end of one cleanup run to the start of the next, and a run's time budget | 60 | whole number, 5 to 1440 |
  | `METRICS_CLEANUP_BATCH_SIZE` | most checks deleted by one batch | 1000 | whole number, 100 to 100000 |
  | `METRICS_CLEANUP_BATCH_PAUSE_SECONDS` | pause after each batch that deleted checks | 0.1 | decimal, 0 to 10 |
  | `METRICS_CLEANUP_STATEMENT_TIMEOUT_SECONDS` | longest time one batch may take on PostgreSQL | 30 | whole number, 1 to 300 |

  The plan measures RNF-1 and RNF-2 with these defaults. If they can't both hold, the owner decides new defaults through a spec change before implementation.
- **RF-2:** IF any of these settings has an invalid value, THEN THE SYSTEM SHALL refuse to start. With the project start command, it logs the existing "Invalid settings" message, with one line per error that names the setting and the reason. A whole number is written with decimal digits only, so `30.0` is invalid. A retention shorter than `FAIL_THRESHOLD` + 1 days is refused with a reason that names both settings. For example, a `FAIL_THRESHOLD` of 30 or more needs a retention above the default, set explicitly. `FAIL_THRESHOLD` itself keeps its current rules: values below 1 are outside this spec, and the retention minimum is then 1 day. All values of the four cleanup settings in their ranges may be combined.

Running:
- **RF-3:** WHEN the application has finished all its start-up steps, just before it begins serving requests, THE SYSTEM SHALL start one cleanup run in the background. With demo mode on, these steps include seeding, a due reset and starting the demo jobs (spec 003c). Request handling SHALL begin without waiting for the run.
- **RF-4:** WHILE the application is running, THE SYSTEM SHALL start the next cleanup run one cleanup interval after the previous run ended (fixed delay). Runs in one process therefore never overlap.
- **RF-5:** WHEN a cleanup run runs, THE SYSTEM SHALL delete expired checks of every service, whether active, paused, seeded or created by a visitor, in batches of at most the batch size. Each batch is committed on its own and followed by the batch pause when it deleted checks. Checks deleted before a stop or failure stay deleted.
- **RF-6:** THE SYSTEM SHALL never delete a check whose check time is at or after the run's cutoff, and the cleanup SHALL never delete or change a service.
- **RF-7:** THE SYSTEM SHALL run the cleanup outside the workers that run scheduled checks and demo jobs. A blocked cleanup leaves every check and demo job running on time. The cleanup uses at most one connection from the connection pool that requests and checks share. It may hold one dedicated connection more for RF-8. Waiting longer than the pool's timeout for a connection is a failure under RF-11.
- **RF-8:** WHILE a cleanup run is active in another process on the same PostgreSQL database, THE SYSTEM SHALL not start another one there. A due run that finds one active is a skipped run: it logs one INFO line saying so, and the next one is due one interval later (RF-4). A run's claim ends when its process or its database session ends, so a dead process never blocks later runs. This applies to several API processes with demo mode off, including several workers of one server. The claim is held on a session of its own, so it needs a direct (non-pooled) PostgreSQL endpoint, as spec 003d's lock does. On SQLite, which serves one process, there is no cross-process claim.
- **RF-9:** WHEN a cleanup run has been running for one cleanup interval, THE SYSTEM SHALL start no further batch, and the run ends as "stopped early". A run therefore lasts at most one interval plus one batch and its pause. The next run, one interval later, continues with the rest.
- **RF-10:** WHILE a demo reset is running (spec 003c), THE SYSTEM SHALL not start a cleanup batch.
  - The reset counts as running from the moment it starts, including its wait for in-flight writes, until it ends or fails. A reset waiting for a retry is not running.
  - A run waits between batches until the reset ends, and the wait counts towards the run's time budget.
  - A reset that becomes due during a batch waits for that batch to end before its own time limit starts. The statement timeout bounds that wait. This is the one change to spec 003c's procedure.
  - Demo mode runs one process (spec 003d), so the signal is in-process. With demo mode off there is no reset.
  - **Amendment to spec 003c RF-8**, recorded in 003c when this spec is approved: the reset's maximum duration counts from after this wait, and the wait is bounded by the cleanup statement timeout. The slot is still fixed when the reset starts (003c RF-4, RF-6), and nothing else in 003c changes. With no batch in progress the wait is zero, so 003c's existing tests stay valid.
- **RF-11:** IF a batch fails, including by reaching the statement timeout or by losing a lock conflict, THEN THE SYSTEM SHALL end the run as "failed" and keep serving requests and running checks. The next run starts one interval later. An error inside a run never stops later runs.
- **RF-12:** WHEN the application begins a graceful stop (a stop signal), or loses the demo lock (spec 003d), THE SYSTEM SHALL start no further cleanup batch.
  - On a graceful stop, the run ends as "stopped" after the batch in progress. The application's stop doesn't wait for it, as today, so the end line appears only if that batch ends before the process exits.
  - A batch that hasn't committed when the process exits is rolled back by the database.
  - On loss of the demo lock, the process exits within spec 003d's bound, and no further batch can start in the meantime.
  - The cleanup never keeps the process from exiting.

Visibility:
- **RF-13:** WHEN a cleanup run starts, THE SYSTEM SHALL log one INFO line with its cutoff in ISO 8601 UTC. This happens before any batch. WHEN the run ends, THE SYSTEM SHALL log one line, which the plan fixes exactly and the tests assert. The end line is logged at INFO level if the run completed, stopped early or stopped, and at WARNING if it failed. It contains:
  - the outcome: completed, stopped early, stopped, or failed;
  - the number of checks deleted by this run;
  - the cutoff, in ISO 8601 UTC;
  - the duration in seconds;
  - for a failure, the error's type name only, never its message, so no connection string, host or credential appears.

  The line is logged also when the run deleted nothing.
- **RF-14:** THE SYSTEM SHALL keep the API unchanged: the same endpoints, request and response schemas, and API schema document.

Effects on reads:
- **RF-15:** THE SYSTEM SHALL compute the aggregated status exactly as today: the same UP/DOWN rule, uptime window and average formula, over the checks that are stored.
- **RF-16:** THE SYSTEM SHALL keep the metrics endpoint's `hours` filter at its current range (1 to 8760). A request reaching before the cutoff returns the stored checks in that range, with `total` counting stored checks only, and no error.

Documentation:
- **RF-17:** THE SYSTEM SHALL document, in the README for operators and API clients and in the architecture document for maintainers:
  - the settings, their defaults and allowed values;
  - that stored history covers the retention period plus the checks waiting for the next run. That is at most about two cleanup intervals more, and more if runs are skipped or fail;
  - that the average response time covers the stored checks;
  - that a service whose checks have all expired is missing from the aggregated status until its next check;
  - that deleted rows may not shrink the database's disk use right away;
  - that the cutoff follows the application's clock while check times follow the database's clock, so the period is exact only up to the difference between them.

## Non-functional requirements

- **RNF-1 (Responsiveness during cleanup):** measured locally with PostgreSQL 15 in a container.
  - **Setup:** the starting table holds 1,000,000 expired checks and 100,000 retained checks over 10 services. All 10 are active, checked every 10 s, against a local stub that answers at once.
  - **First, a baseline:** 2 minutes without cleanup.
  - **Then a run with default settings:** a client sends `GET /health` and `GET /api/v1/status` once a second each, throughout the run and with at least 100 samples per endpoint.
  - **Pass condition:** each endpoint's 95th percentile response time is under 1 s, and every scheduled check during the run is stored, with consecutive check times of each service within its interval ± 2 s.
  - Both runs are recorded.
- **RNF-2 (Cleanup throughput):** in the same setup, one run with default settings deletes the 1,000,000 expired checks within 10 minutes. The plan records the time and the batch count.
- **RNF-3 (Concurrency safety), verified on PostgreSQL by repeated tests (the plan sets the repetitions):**
  - a cleanup run alongside scheduled checks, service deletions and a demo reset: no check, deletion or reset fails because of the cleanup. A cleanup batch that loses a lock conflict fails under RF-11 and is retried at the next run;
  - two processes starting a cleanup at the same time: one runs and one skips.
- **RNF-4 (No regression):** all existing tests pass unchanged in what they assert. The API schema document is identical. Required checks stay green, and coverage stays at or above the floor.
- **RNF-5 (Tested logic):** these are pure rules, tested first with an injected clock:
  - the cutoff and the expiry rule;
  - the settings validation;
  - the time budget (RF-9);
  - the outcome and the log line.

  Deletion behavior is also tested on PostgreSQL.
- **RNF-6 (No new dependency):** no new runtime dependency. Any schema change, for example an index, needs the owner's approval through the plan.
- **RNF-7 (Demo cost):** on the public demo, a run that finds nothing expired takes one quick query. The plan estimates the added Neon compute per day against the free allowance.

## Edge cases

- **First start on an existing database** with years of checks: runs delete them over one or more intervals (RF-9), and requests and checks keep working (RNF-1). If the process stops, the next start continues.
- **The application was stopped for longer than the retention period:** the start-up run deletes all of a service's checks, and the service is missing from the aggregated status until its next check (owner decision).
- **An active service:** its check interval is at most one day (86,400 s), and the shortest period is `FAIL_THRESHOLD` + 1 days. So while the application runs, each active service keeps at least `FAIL_THRESHOLD` stored checks, apart from its start-up and restarts. A restart can postpone a service's next check by up to one interval.
- **A paused service:** it gets no new checks, so its checks expire like any others. Paused services aren't in the aggregated status, so nothing changes there.
- **The retention period is shortened:** the next start's first run deletes the newly expired checks. If it is lengthened, checks already deleted don't come back.
- **A run reaches its time budget:** it ends as "stopped early" (RF-9), and the next run continues one interval later. Repeated "stopped early" lines tell the operator that the backlog is larger than one interval's capacity. A statement timeout as long as the shortest interval (300 s) lets one batch use a whole budget. That combination is allowed and documented.
- **A batch hangs on a lock or a stalled connection:** the statement timeout ends it on PostgreSQL. The run fails (RF-11), and the next run starts normally. On SQLite there is no statement timeout, so a hang isn't bounded. SQLite is for tests and local development only.
- **The application sleeps (public demo):** no run happens while it sleeps. A wake is a new start, so RF-3's run catches up.
- **A check is stored during a cleanup run:** it is newer than the run's cutoff, so it is kept.
- **The application and database clocks differ:** a check is expired only by the application's clock, so the period is exact up to the difference (RF-17). A check time in the future is kept until the cutoff passes it.
- **The clock moves backwards:** the cutoff moves back with it, and fewer checks are expired. If it moves forwards, more checks become expired. There is no guard: the cutoff always follows the application's clock.
- **A service is deleted while a run deletes its checks:** both succeed (RNF-3).
- **A demo reset becomes due during a run:** the reset waits for the batch in progress, and the run waits between batches until the reset ends (RF-10). Both succeed.
- **Demo mode on:** only the process holding the demo lock serves (spec 003d), so only it runs cleanups. If the lock is lost, no further batch starts and the process exits (RF-12). The committed batches stay deleted.
- **Several workers with demo mode off:** each worker's start-up run is due at the same time. One runs and the others log a skip line (RF-8). Each worker then counts its own interval from its own run or skip.
- **Started without migrations** (for example, the development command): if the metrics table doesn't exist, the run fails (RF-11). The next run retries.
- **SQLite (the default test database):** it has no statement timeout, so RF-1's statement timeout applies on PostgreSQL only. It stores the database-set check time to the second, so the exact-cutoff boundary is tested on PostgreSQL.
- **The 24-hour uptime window:** the shortest period is longer than a day, so uptime uses the same checks as today. The average response time covers the stored checks, which can include up to about two cleanup intervals beyond the period (RF-17).
- **Paging the metrics endpoint during a run:** only checks before the cutoff disappear. Pages of newer checks are unaffected, and `total` may shrink between pages.

## Out of scope

- A retention period per service, or a "keep forever" value.
- Archiving, exporting or downsampling old checks into summaries.
- Showing the retention period or cleanup runs in the API, or a manual cleanup command.
- Reclaiming disk space beyond what the database does by itself (for example, a manual vacuum).
- Changing the uptime window, the UP/DOWN rule or the average formula. What the figures cover changes only because fewer checks are stored (RF-15).
- Deleting services, including services with no recent checks.
- Reading the settings again without a restart.

## Completion criteria

1. Every setting works with its default. Each invalid value refuses start-up with the RF-2 message, and so does a retention shorter than `FAIL_THRESHOLD` + 1 days. The tests show both.
2. Tests with an injected clock show that a run deletes exactly the expired checks of every kind of service, and keeps a check exactly at the cutoff. The same is shown on PostgreSQL.
3. Tests show:
   - the start-up run, with serving not waiting for it;
   - the fixed-delay periodic run;
   - the skip while another process's run is active, on PostgreSQL;
   - checks and demo jobs running on time while a cleanup is blocked (RF-7);
   - the time budget;
   - no new batch after a stop signal or a demo-lock loss;
   - the wait during a demo reset, and the reset waiting for a batch in progress;
   - a failing batch (including a statement timeout on PostgreSQL) logged without its message, with the next run still starting.
4. The RF-13 start line, and the end line exactly as the plan fixes it, appear for each outcome and for a run that deleted nothing.
5. RNF-1 and RNF-2 are measured as defined, and the figures are recorded in `validation.md`.
6. RNF-3's concurrency tests pass on PostgreSQL.
7. The API schema document is unchanged, and all required checks are green.
8. The README and architecture document cover RF-17, and the constitution lists the approved exception.
9. After the merge, the public demo's log shows a completed start-up run.

## Open questions

None. The plan measures the defaults (RF-1) and asks the owner if they don't meet RNF-1 and RNF-2, or if an index is needed (RNF-6).
