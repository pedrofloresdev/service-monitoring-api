# Constitution - Service Monitoring API

Non-negotiable principles. Specs, plans and code must respect them. Changing one requires explicit approval from the owner.

1. **Correct health data first.** Status, uptime and response times must reflect real checks; never fabricate, drop or silently alter a metric.
2. **Spec is the source of truth.** Not in the spec = not built.
3. **Config-driven.** Thresholds, timeouts and intervals live in settings loaded from the environment.
4. **Pure logic separated and tested.** Status rules and aggregation are functions with tests written first.
5. **Files are the source of truth.** Schema changes only through Alembic migrations; nothing configured by hand in a DB console.
6. **Monitoring must not break the API.** A failing or slow check never crashes the scheduler or blocks request handling; every check has a timeout.
7. **Secure by default.** No secrets in code or settings defaults; validate all input through schemas.
8. **English and strict.** Everything in English; type hints on all functions.
9. **Small steps.** One task at a time, each verifiable, each committed.

## Approved exceptions

Exceptions approved by the owner, each limited to what its spec describes. The principles above are unchanged.

- **Principle 1, spec 001 (migration drift):** a one-time deletion of legacy metrics whose `checked_at` is NULL, reported with its count by migration `a62134b6f191`. Approved 2026-11-12 (`specs/001-migration-drift/spec.md`, RF-3 and OQ-1).
- **Principle 5, spec 004 (demo deploy):** Neon account operations for the public demo's database are done by hand in Neon's console. They are limited to: the one-time setup (project, region, PostgreSQL version, role, direct endpoint), changing the database password, restoring an archived project, read-only inspection, and recreating the database before go-live only. Every setting is recorded in `docs/deployment.md`. The schema still changes only through migrations, and data only through the API. Approved 2026-11-29 (`specs/004-demo-deploy/spec.md`, "Owner-approved exception to constitution principle 5").
- **Principle 1, spec 003c (demo reset):** while demo mode is on, each reset deletes every visitor service together with its stored checks. Seeded and ordinary services' checks are never deleted. Approved 2026-11-23 (`specs/003c-demo-reset/spec.md`, "Owner-approved exception to constitution principle 1").
- **Principle 1, spec 005 (metrics retention):** the automatic deletion of stored checks older than the configured retention period (`METRICS_RETENTION_DAYS`). No service and no check inside the period is deleted. Each cleanup run logs its cutoff before deleting and its count when it ends. If the process exits during a run, the count may be missing, but the start line records the rule applied. Approved 2026-11-30 (`specs/005-metrics-retention/spec.md`, "Owner-approved exception to constitution principle 1").
