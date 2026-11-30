# Spec 005 - Metrics retention

Status: draft

## Context and goal

Every check the API runs is stored as a metric, and nothing is ever deleted. The metrics table grows without bound:
- a service checked every 60 s adds 1,440 checks a day, about 525,000 a year;
- the public demo stores about 0.3 MB a day while awake (spec 004, plan §5), on a free database with a fixed storage limit.

Over time this costs storage and makes queries over a service's history slower.

Goal: keep only the checks from a configurable recent period, and delete older ones automatically. The stored checks then stay bounded by the number of services, their check intervals, and the period plus one cleanup interval, as long as each cleanup run completes (RF-9 reports when one doesn't).

Owner decisions (2026-11-30) that shape this spec:
- **Deleting by age is an approved exception to constitution principle 1** (below). The principle itself is unchanged.
- **The period is always on.** The default is 30 days, configurable in whole days from 1 to 3650. There is no "keep forever" value.
- **The cleanup runs at start-up, then periodically.** The default interval is one hour, configurable. It deletes in batches, so requests and checks keep working, and a failure only waits for the next run.
- **Strictly by age.** Every check older than the period is deleted, with no exception for a service's latest checks.
- **Visible only in the logs.** Each run logs what it deleted. The API and its schema document don't change. The same rule applies to every service, and to the public demo with the default settings.
- **Derived figures aren't a principle 1 violation** (clarify pass 1, items 42 and 43). The figures are computed from the real checks that exist, and nothing is invented or altered. This covers two effects:
  - the average response time in the aggregated status covers only the retained checks;
  - a service whose checks have all expired is missing from the aggregated status until its next check, as a service with no checks is today.

  The README states both. The exception below stays limited to deleting expired checks.

Clarify pass 1 (51 items) was resolved on 2026-11-30. Its answers are written into the requirements below.

## Owner-approved exception to constitution principle 1

Principle 1 says a metric is never fabricated, dropped or silently altered. The owner approves this exception (2026-11-30), limited to what this spec describes:
- the automatic deletion of stored checks whose check time is older than the configured retention period;
- nothing else is deleted: no service, and no check inside the period;
- no deletion is silent. Every cleanup run logs how many checks it deleted and its cutoff, whether it completed, stopped early or failed (RF-11, RF-12).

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
- **Cleanup run:** one pass that deletes expired checks in batches until none is left, it reaches its time budget (RF-9), it fails, or the application stops.
- **Batch:** one deletion of at most the batch size of expired checks, committed on its own.

## Functional requirements

Settings:
- **RF-1:** THE SYSTEM SHALL read these settings, always, whether demo mode is on or off, once at start-up. A change takes effect at the next start.

  | Setting | Meaning | Default | Allowed values |
  |---|---|---|---|
  | `METRICS_RETENTION_DAYS` | retention period | 30 | whole number, 1 to 3650 |
  | `METRICS_CLEANUP_INTERVAL_MINUTES` | time between the starts of two cleanup runs | 60 | whole number, 5 to 1440 |
  | `METRICS_CLEANUP_BATCH_SIZE` | most checks deleted by one batch | 1000 | whole number, 100 to 100000 |
  | `METRICS_CLEANUP_BATCH_PAUSE_SECONDS` | pause after each batch that deleted checks | 0.1 | decimal, 0 to 10 |
  | `METRICS_CLEANUP_STATEMENT_TIMEOUT_SECONDS` | longest time one batch may take on PostgreSQL | 30 | whole number, 1 to 300 |

  The plan measures RNF-1 and RNF-2 with these defaults. If they can't both hold, the owner decides new defaults through a spec change before implementation.
- **RF-2:** IF any of these settings has an invalid value, THEN THE SYSTEM SHALL refuse to start. It logs the existing "Invalid settings" message, with one line per invalid setting that names the setting and its allowed values.

Running:
- **RF-3:** WHEN the application has finished its start-up steps (including a due demo reset, spec 003c), THE SYSTEM SHALL start one cleanup run in the background. Request handling SHALL begin without waiting for it.
- **RF-4:** WHILE the application is running, THE SYSTEM SHALL start a cleanup run every cleanup interval, counted from the start of the start-up run (fixed rate).
- **RF-5:** WHEN a cleanup run runs, THE SYSTEM SHALL delete expired checks of every service, whether active, paused, seeded or created by a visitor, in batches of at most the batch size. Each batch is committed on its own and followed by the batch pause when it deleted checks. Checks deleted before a stop or failure stay deleted.
- **RF-6:** THE SYSTEM SHALL never delete a check whose check time is at or after the run's cutoff, and the cleanup SHALL never delete or change a service.
- **RF-7:** THE SYSTEM SHALL run the cleanup without reducing the capacity used for scheduled checks and requests. A running cleanup never delays a scheduled check, and it uses at most one database connection at a time.
- **RF-8:** WHILE a cleanup run is active anywhere on the same database, THE SYSTEM SHALL not start another one. A due run that finds one active is skipped and logs one INFO line saying so. This also holds for several API processes with demo mode off.
- **RF-9:** WHEN a cleanup run has been running for one cleanup interval, THE SYSTEM SHALL start no further batch, and the run ends as "stopped early". The next run continues with the rest.
- **RF-10:** WHILE a demo reset is running (spec 003c), THE SYSTEM SHALL not start a cleanup batch. A run waits between batches until the reset ends. A reset that starts during a batch waits at most for that batch, which the statement timeout bounds.
- **RF-11:** IF a batch fails, including by reaching the statement timeout, THEN THE SYSTEM SHALL end the run as "failed" and keep serving requests and running checks. The next run starts at the next interval. An error inside a run never stops later runs.
- **RF-12:** WHEN the application stops during a cleanup run, THE SYSTEM SHALL start no further batch, and the run ends as "stopped". The application's stop waits at most for the batch in progress.

Visibility:
- **RF-13:** WHEN a cleanup run ends, THE SYSTEM SHALL log one line, which the plan fixes exactly and the tests assert. The line is logged at INFO level if the run completed, stopped early or stopped, and at WARNING if it failed. It contains:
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
  - that stored history covers the retention period, plus up to one cleanup interval of checks waiting for the next run;
  - that the average response time covers the stored checks;
  - that a service whose checks have all expired is missing from the aggregated status until its next check;
  - that deleted rows may not shrink the database's disk use right away;
  - that the cutoff follows the application's clock while check times follow the database's clock, so the period is exact only up to the difference between them.

## Non-functional requirements

- **RNF-1 (Responsiveness during cleanup):** measured locally with PostgreSQL 15 in a container. The starting table holds 1,000,000 expired checks and 100,000 retained checks over 10 services, all 10 active and checked every 10 s. During a cleanup run with default settings:
  - a client sends `GET /health` and `GET /api/v1/status` once a second each, and each endpoint's 95th percentile response time is under 1 s;
  - no service's stored checks have a gap longer than twice its interval.
- **RNF-2 (Cleanup throughput):** in the same setup, the run deletes the 1,000,000 expired checks within 10 minutes, possibly over several runs if a run stops early. The plan records the time and the batch count.
- **RNF-3 (Concurrency safety), verified on PostgreSQL by repeated tests (the plan sets the repetitions):**
  - a cleanup run alongside scheduled checks, service deletions and a demo reset: none of them fails or deadlocks;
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
- **The application was stopped for longer than the retention period:** the start-up run deletes all of a service's checks, and the service is missing from the aggregated status until its next check (owner decision). A service's check interval is at most one day (86,400 s), which is never longer than the shortest period. So a running service always has a check within the period.
- **The retention period is shortened:** the next start's first run deletes the newly expired checks. If it is lengthened, checks already deleted don't come back.
- **A run reaches its time budget:** it ends as "stopped early" (RF-9), and the next run continues. Repeated "stopped early" lines tell the operator that the backlog is larger than one interval's capacity.
- **A batch hangs on a lock or a stalled connection:** the statement timeout ends it on PostgreSQL. The run fails (RF-11), and the next run starts normally.
- **The application sleeps (public demo):** no run happens while it sleeps. A wake is a new start, so RF-3's run catches up.
- **A check is stored during a cleanup run:** it is newer than the run's cutoff, so it is kept.
- **The application and database clocks differ:** a check is expired only by the application's clock, so the period is exact up to the difference (RF-17). A check time in the future is kept until the cutoff passes it.
- **The clock moves backwards:** the cutoff moves back with it, and fewer checks are expired. If it moves forwards, more checks become expired. There is no guard: the cutoff always follows the application's clock.
- **A service is deleted while a run deletes its checks:** both succeed (RNF-3).
- **A demo reset becomes due during a run:** the run waits between batches until the reset ends (RF-10). Both succeed.
- **Demo mode on:** only the process holding the demo lock serves (spec 003d), so only it runs cleanups. If the lock is lost, the process exits, and the committed batches stay deleted.
- **Started without migrations** (for example, the development command): if the metrics table doesn't exist, the run fails (RF-11). The next run retries.
- **SQLite (the default test database):** it has no statement timeout. RF-1's statement timeout applies on PostgreSQL only.
- **A retention period of 1 day:** the 24-hour uptime window never reaches before the cutoff of the last run, so uptime uses the same checks as today.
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

1. Every setting works with its default. Each invalid value refuses start-up with the RF-2 message, and the tests show it.
2. Tests with an injected clock show that a run deletes exactly the expired checks of every kind of service, and keeps a check exactly at the cutoff. The same is shown on PostgreSQL.
3. Tests show:
   - the start-up run, with serving not waiting for it;
   - the fixed-rate periodic run;
   - the skip while another run is active;
   - the time budget;
   - the stop between batches when the application stops;
   - the wait during a demo reset;
   - a failing batch (including a statement timeout on PostgreSQL) logged without its message, with the next run still starting.
4. The RF-13 line appears, exactly as the plan fixes it, for each outcome and for a run that deleted nothing.
5. RNF-1 and RNF-2 are measured as defined, and the figures are recorded in `validation.md`.
6. RNF-3's concurrency tests pass on PostgreSQL.
7. The API schema document is unchanged, and all required checks are green.
8. The README and architecture document cover RF-17, and the constitution lists the approved exception.
9. After the merge, the public demo's log shows a completed start-up run.

## Open questions

None. The plan measures the defaults (RF-1) and asks the owner if they don't meet RNF-1 and RNF-2, or if an index is needed (RNF-6).
