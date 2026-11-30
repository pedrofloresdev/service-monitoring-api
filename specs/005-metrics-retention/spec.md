# Spec 005 - Metrics retention

Status: draft

## Context and goal

Every check the API runs is stored as a metric, and nothing is ever deleted. The metrics table grows without bound:
- a service checked every 60 s adds 1,440 checks a day, about 525,000 a year;
- the public demo stores about 0.3 MB a day while awake (spec 004, plan §5), on a free database with a fixed storage limit.

Over time this costs storage and makes queries over a service's history slower.

Goal: keep only the checks from a configurable recent period, and delete older ones automatically, so that the stored checks stay bounded by the number of services, their check intervals and the period.

Owner decisions (2026-11-30) that shape this spec:
- **Deleting by age is an approved exception to constitution principle 1** (below). The principle itself is unchanged.
- **The period is always on.** The default is 30 days, configurable in whole days from 1 to 3650. There is no "keep forever" value.
- **The cleanup runs at start-up, then periodically.** The default interval is one hour, configurable. It deletes in small batches, so requests and checks keep working, and a failure only waits for the next run.
- **Strictly by age.** Every check older than the period is deleted, with no exception for a service's latest checks.
- **Visible only in the logs.** Each run logs what it deleted. The API and its schema document don't change. The same rule applies to every service, and to the public demo with the default period.

## Owner-approved exception to constitution principle 1

Principle 1 says a metric is never fabricated, dropped or silently altered. The owner approves this exception (2026-11-30), limited to what this spec describes:
- the automatic deletion of stored checks whose check time is older than the configured retention period;
- nothing else is deleted: no service, and no check inside the period;
- each cleanup run logs how many checks it deleted and the cutoff time, so no deletion is silent.

The exception is added to the constitution's "Approved exceptions" list when this spec is approved.

## Users

- **Operators** (anyone running the API, including the owner on the public demo) want storage to stay bounded without manual database work.
- **API clients** read status and metrics. They need to know that history covers only the retention period.

## User stories

- As an operator, I set the retention period once, and the database stops growing beyond what that period needs, without my intervention.
- As an operator, I read in the logs when each cleanup ran, how many checks it removed and up to what time.
- As an API client, I can still read every check from the retention period, and `GET /api/v1/status` keeps working while a cleanup runs.

## Definitions

- **Check:** one stored metric, which has a check time.
- **Retention period:** the setting, in whole days.
- **Cutoff:** the current time minus the retention period, computed in UTC when a cleanup run starts.
- **Expired check:** a check whose check time is strictly earlier than the cutoff. A check exactly at the cutoff is kept.
- **Cleanup run:** one pass that deletes the expired checks that exist at its cutoff.

## Functional requirements

Settings:
- **RF-1:** THE SYSTEM SHALL read the retention period from a setting in whole days. The default is 30, and the allowed range is 1 to 3650.
- **RF-2:** THE SYSTEM SHALL read the cleanup interval from a setting. The default is one hour. The plan proposes the unit and the allowed range, and the shortest allowed interval is at least 5 minutes.
- **RF-3:** IF either setting is missing a valid value (not a whole number, or outside its range), THEN THE SYSTEM SHALL refuse to start with a message that names the setting and its allowed range, as for the other settings.

Cleanup:
- **RF-4:** WHEN the application has started, THE SYSTEM SHALL run one cleanup run. This run SHALL NOT delay the start of request handling.
- **RF-5:** WHILE the application is running, THE SYSTEM SHALL start a cleanup run once per cleanup interval after the start-up run.
- **RF-6:** WHEN a cleanup run runs, THE SYSTEM SHALL delete every check that was expired at its cutoff, for every service: active, paused, seeded or created by a visitor.
- **RF-7:** THE SYSTEM SHALL never delete a check whose check time is at or after the cutoff, and SHALL never delete or change a service.
- **RF-8:** THE SYSTEM SHALL delete expired checks in batches with a bounded size, each committed on its own. Checks deleted before a failure stay deleted, and the next run deletes the rest.
- **RF-9:** IF a cleanup run is still running when the next one is due, THEN THE SYSTEM SHALL skip the due run, so that at most one cleanup run is active in a process at a time.
- **RF-10:** IF a cleanup run fails (for example, the database is unavailable), THEN THE SYSTEM SHALL log the failure without credentials or connection strings, keep serving requests and running checks, and try again at the next interval.

Visibility:
- **RF-11:** WHEN a cleanup run ends, THE SYSTEM SHALL log one line at INFO level with the number of checks deleted, the cutoff time in UTC and the run's duration. The line is also logged when nothing was deleted.
- **RF-12:** THE SYSTEM SHALL keep the API unchanged: the same endpoints, request and response schemas, and API schema document.

Effects on reads:
- **RF-13:** THE SYSTEM SHALL compute `avg_response_time_ms` in the aggregated status from the stored checks, as today. After this spec, those are the checks within the retention period, and the user documentation says so.
- **RF-14:** WHEN a metrics query asks for a time range that is partly or wholly before the cutoff, THE SYSTEM SHALL return only the stored checks in that range, without an error. A range that is wholly expired returns an empty page.

Documentation:
- **RF-15:** THE SYSTEM SHALL document, for operators and API clients:
  - both settings, their defaults and ranges;
  - that history and the average response time cover only the retention period;
  - that a service whose checks have all expired is missing from the aggregated status until its next check, as a service with no checks is today;
  - that deleted rows may not shrink the database's disk use right away.

## Non-functional requirements

- **RNF-1 (Responsiveness during cleanup):** on PostgreSQL 15, while a cleanup run deletes 1,000,000 expired checks:
  - `GET /health` and `GET /api/v1/status` each answer within 1 s at the 95th percentile;
  - scheduled checks keep being stored on time.

  The plan measures this on a scratch database.
- **RNF-2 (Cleanup throughput):** on PostgreSQL 15, deleting 1,000,000 expired checks completes within 10 minutes. The plan measures it.
- **RNF-3 (Concurrency safety):** a cleanup run never makes a scheduled check, an API request, or a demo reset (spec 003c) fail or deadlock. With demo mode off, several API processes may run their own cleanups at the same time without errors.
- **RNF-4 (No regression):** all existing tests pass unchanged in what they assert. The API schema document is identical. Required checks stay green, and coverage stays at or above the floor.
- **RNF-5 (Tested logic):** the cutoff and expiry rules and the settings validation are tested first, with an injected clock. Deletion behavior is also tested on PostgreSQL.
- **RNF-6 (No new dependency):** no new runtime dependency. Any schema change (for example an index) needs the owner's approval through the plan.

## Edge cases

- **First start on an existing database** with years of checks: the start-up run deletes them in batches, possibly over a long time. Requests and checks keep working (RNF-1). If the process stops during it, the next start continues.
- **The application was stopped for longer than the retention period:** the start-up run deletes all of a service's checks, and the service is missing from the aggregated status until its next check runs. This is accepted.
- **The retention period is shortened:** the next run deletes the newly expired checks. If it is lengthened, checks already deleted don't come back.
- **A cleanup run takes longer than the interval:** the due run is skipped (RF-9), and the next one starts at the following interval.
- **The application sleeps (public demo):** no run happens while it sleeps. At wake, the start-up run catches up.
- **A check is stored during a cleanup run:** it is newer than the run's cutoff, so it is kept.
- **The clock moves backwards:** the cutoff moves back with it, and fewer checks are expired. Nothing newer than the real cutoff is ever deleted. If it moves forwards, more checks become expired. The cutoff always follows the system clock in UTC.
- **A service is deleted while a run deletes its checks:** the service deletion behaves as today, and the cleanup run doesn't fail.
- **A demo reset runs at the same time:** both finish without errors (RNF-3). The reset deletes the visitor services and their checks, and the cleanup deletes expired checks.
- **Demo mode on:** cleanup runs only in the process that holds the demo lock, because only that process serves (spec 003d). The seeded services' checks follow the same period.
- **A retention period of 1 day:** the 24-hour uptime figure still has all its checks, because the period covers the full window.

## Out of scope

- A retention period per service, or a "keep forever" value.
- Archiving, exporting or downsampling old checks into summaries.
- Showing the retention period or cleanup runs in the API, or a manual cleanup command.
- Reclaiming disk space beyond what the database does by itself (for example, a manual vacuum).
- Changing the uptime window, or the rules for UP/DOWN and the average.
- Deleting services, including services with no recent checks.

## Completion criteria

1. Both settings work with their defaults. An invalid value refuses start-up with the documented message, and the tests show it.
2. Tests with an injected clock show that a run deletes exactly the expired checks of every kind of service and keeps a check exactly at the cutoff. The same is shown on PostgreSQL.
3. The start-up run, the periodic run and the skip of an overlapping run are shown by tests. A failing run is logged without credentials and retried at the next interval, and requests keep working meanwhile.
4. The log line of RF-11 appears for a run that deletes checks and for one that deletes nothing.
5. RNF-1 and RNF-2 are measured on PostgreSQL 15 with 1,000,000 expired checks, and the figures are recorded in `validation.md`.
6. A demo reset and a cleanup run at the same time both succeed on PostgreSQL, and two concurrent cleanups (demo mode off) both succeed.
7. The API schema document is unchanged, and all required checks are green.
8. The documentation covers RF-15, and the constitution lists the approved exception.
9. After the merge, the public demo logs a cleanup run at start-up.

## Open questions

None.
