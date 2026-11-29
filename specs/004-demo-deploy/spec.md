# Spec 004 - Public demo deployment

Status: draft

## Context and goal

Specs 003a to 003d made the API safe to expose as a public demo: protected seeded services, visitor caps, a single-process lock, a daily reset, rate limits and client identification behind trusted proxies. Nobody can try it yet, because it only runs locally.

Goal: run the API publicly in demo mode at a stable HTTPS address, on free tiers, so that reviewers can try it from the README without installing anything. New versions reach the demo automatically after a merge to `master` that passes CI.

Owner decisions that shape this spec:
- **Free tiers, sleeping accepted.** The total cost is zero. The demo may sleep when idle, and may sometimes be unavailable. The README says so.
- **The database is Neon** (managed PostgreSQL), named by the owner. The plan chooses the API host against the requirements below.
- **Automatic deploys** on every merge to `master` that passes CI.
- **The host's free subdomain** is the public address (one proxy in front of the API, so `DEMO_TRUSTED_PROXY_HOPS = 1`).
- **Documented defaults** for every demo tunable except the proxy hops and the seeded services. The owner confirms the seed list before going live.
- **Downtime is accepted and stated.** There are no backups, no external monitoring and no paid fallback.

## Users

- **Reviewers and recruiters** open the README link and try the API in the browser (`/docs`) or with `curl`.
- **The owner** merges PRs, sees each deploy happen, and checks the demo after it.

## User stories

- As a reviewer, I open the live URL from the README and see the seeded services with real check history, without installing anything.
- As a reviewer, I register a service of my own, watch it being checked, and understand from the README that it disappears at the next daily reset.
- As a reviewer, when the demo is asleep, I know from the README that the first request may take a while.
- As the owner, a merged PR reaches the demo without manual steps, and a PR that fails CI never does.
- As the owner, no credential is ever visible in the repository, the README, CI logs or application logs.

## Definitions

- **Live demo:** the publicly reachable instance of the API, running with demo mode on.
- **Sleep:** the host stops the instance after a period without incoming requests, and starts it again on the next request (**wake**).
- **Deploy:** replacing the running live demo with a new version built from a `master` commit.
- **Credential:** any value that grants access, such as the database connection string with its password, or a deploy token.

## Functional requirements

### Address and transport
- **RF-1:** THE SYSTEM SHALL serve the live demo at the host's free HTTPS subdomain, with a valid certificate.
- **RF-2:** IF a request arrives over plain HTTP, THEN THE SYSTEM SHALL NOT serve an API response over plain HTTP. It either redirects to HTTPS or refuses.

### Running in demo mode
- **RF-3:** THE SYSTEM SHALL run the live demo with demo mode on, through the project start command (spec 003d), as a single process in a single instance.
- **RF-4:** THE SYSTEM SHALL configure the live demo with the documented default for every demo tunable, with two exceptions:
  - trusted proxy hops set to 1;
  - a seed list of 2 to 5 services, confirmed by the owner before going live.
- **RF-5:** Every seeded service SHALL meet both of these conditions:
  - its URL is a well-known, stable, public site that answers with its expected status code;
  - light periodic checks are an acceptable use of the site (no site that forbids automated requests).
- **RF-6:** WHEN the live demo is running, THE SYSTEM SHALL identify clients as spec 003b RF-8 describes with 1 hop. Requests from two different networks count as two clients. A client-supplied `X-Forwarded-For` value does not change which client a request is counted as.

### Database
- **RF-7:** THE SYSTEM SHALL store the live demo's data in a managed PostgreSQL database on Neon's free tier. Its major version SHALL be the one CI uses for the PostgreSQL checks (15).
- **RF-8:** THE SYSTEM SHALL connect to the database over an encrypted connection that verifies the server, and SHALL refuse to start if encryption isn't possible.
- **RF-9:** The database connections SHALL keep their session for as long as they are open. The demo lock (spec 003d) is a session lock, so a connection pooler that shares sessions between clients would break it.
- **RF-10:** Schema changes SHALL reach the live database only through the project's migrations, run by the start command at startup. Nothing is changed by hand in a database console (constitution principle 5).

### Credentials and configuration
- **RF-11:** THE SYSTEM SHALL keep every credential only in the host's (or CI's) secret environment settings. A credential SHALL NOT appear in the repository, the README, CI logs or application logs.
- **RF-12:** THE SYSTEM SHALL keep every non-secret part of the deployment configuration in the repository. That means build, start, health check, region, instance count and the non-secret settings. Values in the host's dashboard are limited to credentials.

### Deploys
- **RF-13:** WHEN a commit lands on `master` and all five required CI checks pass for it, THE SYSTEM SHALL deploy that commit to the live demo without manual steps.
- **RF-14:** IF any required CI check fails for a `master` commit, THEN THE SYSTEM SHALL NOT deploy it. Commits from other branches are never deployed.
- **RF-15:** WHILE a deploy replaces the running version, THE SYSTEM SHALL run at most one instance in demo mode. The new version takes over only after the old one releases the demo lock. If it can't get the lock within the lock wait, the deploy fails visibly and the old version keeps running, or the host restarts it.
- **RF-16:** IF a deploy fails (build, migrations, lock or health check), THEN THE SYSTEM SHALL show the failure to the owner in the host's deploy history. The owner SHALL be able to roll back to the previous version from the host.

### Health and restarts
- **RF-17:** THE SYSTEM SHALL use `GET /health` as the host's health check. An instance that stops answering it SHALL be restarted automatically.
- **RF-18:** WHILE an instance is starting (waiting for the demo lock, up to the lock wait setting, then running migrations), THE SYSTEM SHALL NOT mark it failed or restart it.
- **RF-19:** IF the process exits, for example after losing the demo lock (spec 003d), THEN THE SYSTEM SHALL start it again automatically.

### Sleep and wake
- **RF-20:** WHEN a request arrives while the live demo sleeps, THE SYSTEM SHALL wake it and answer that request. It doesn't drop the request with an error, as long as the host's own request timeout allows.
- **RF-21:** WHEN the live demo wakes, THE SYSTEM SHALL resume checks and catch up a missed reset, as specs 003a and 003c already define for a startup. No check is invented for the time it slept (constitution principle 1).

### Documentation
- **RF-22:** THE SYSTEM SHALL document the live demo in a README section that states:
  - the live URL and a link to its interactive docs;
  - what demo mode means for a visitor: protected seeded services, visitor limits, the rate limits and the daily reset time in UTC;
  - that the demo runs on free tiers. It may sleep, the first request after sleeping takes about the measured wake time (RNF-3), the check history has gaps for the time it slept, and it may be temporarily unavailable;
  - that the host's own infrastructure may log client addresses, which the application itself never stores or logs (spec 003b RF-12);
  - how to run the same demo locally instead.
- **RF-23:** THE SYSTEM SHALL document the deployment for maintainers: the setup steps, which credentials exist and where they live (names only), how a deploy happens, how to roll back, and how to check the demo after a deploy.

## Non-functional requirements

- **RNF-1 (Cost):** the live demo costs nothing per month: free tiers only.
- **RNF-2 (Latency while awake):** with the instance awake, 20 sequential `GET /api/v1/status` requests from outside the host have a 95th-percentile response time under 1 s. The host and the database are in the same region.
- **RNF-3 (Wake time):** the time from a request to a sleeping demo until its response is measured three times. The largest value is recorded and stated in the README. There is no target, because the owner accepted sleeping.
- **RNF-4 (No app regression):** the deployment changes no API behavior. With demo mode off, the test suite and the API schema document are unchanged. Any repository change for the deployment passes the five CI checks.
- **RNF-5 (Verification after deploy):** after the first deploy and after each later one the owner checks, these respond on the live URL:
  - `GET /health` returns 200;
  - `GET /api/v1/status` lists the seeded services;
  - `GET /` shows the demo notice.

## Edge cases

- **A deploy overlaps the old instance.** If the host starts the new version before stopping the old one, the new one waits for the demo lock (RF-15). If the old one doesn't stop within the lock wait, the new one exits. That deploy fails visibly, and no two processes ever run demo mode at once.
- **An instance is killed without closing its database connection.** The lock stays held until the database detects the dead connection, through the keepalive settings of spec 003d. If that takes longer than the new instance's lock wait, the start fails and RF-19 starts it again.
- **The database is suspended when the API wakes.** The free tier suspends the database while idle, so the first connection after a wake is slower. The startup must still fit within the lock wait and the health check grace (RF-18).
- **The database restarts or drops connections while the demo runs** (maintenance, free-tier events). The lock heartbeat fails and the process exits (spec 003d), and RF-19 restarts it. Visitor data written before then is kept.
- **A reset is missed while asleep.** It is caught up at the next wake (RF-21, spec 003c).
- **A free-tier monthly limit is reached.** The demo is unavailable until the limit resets. This is accepted and stated in the README (RF-22). There is no paid fallback.
- **A seeded site starts failing or blocks the checks.** The demo shows it as DOWN with real data (principle 1). The owner may replace the seed through a normal PR, which RF-13 then deploys.
- **The host's proxy behaves differently from one appending hop.** For example, it doesn't append the client address, or there are two proxies in front. Then RF-6 fails verification, and the deployment must not go live with hops = 1. The owner amends this spec.
- **A merge to `master` while a deploy is still running.** Only the latest passing commit needs to end up live. An intermediate deploy may be skipped or replaced.
- **Migrations fail on the live database.** The new version doesn't start (spec 003d). The deploy fails and is visible (RF-16), and the owner rolls back or fixes it with a PR.

## Out of scope

- A custom domain, a CDN, or any proxy beyond the host's own.
- Paid tiers, an always-on instance and keeping the instance awake with pings.
- Backups and restore of the demo database (its data is disposable).
- External uptime monitoring or alerting for the demo.
- More than one instance, scaling, a staging environment and preview deploys per PR.
- Changes to API behavior or to the demo features of specs 003a to 003d.
- The hardcoded credentials in the local compose file (a separate known gap). They are never used by the live demo.

## Completion criteria

- The live demo answers at the host's free HTTPS subdomain with demo mode on and the confirmed seeds, and plain HTTP serves no API response (RF-1 to RF-5).
- With 1 hop, two different networks count as two clients and a forged `X-Forwarded-For` is ignored, checked on the live demo by reaching a rate limit from one network while the other still gets 200 (RF-6).
- The database is Neon's free tier on PostgreSQL 15, reached over a verified encrypted connection that keeps its session. The schema matches the migrations (RF-7 to RF-10).
- No credential appears in the repository, its history, the README or CI logs (checked by searching them). All non-secret deployment configuration is in the repository (RF-11, RF-12).
- A merged PR reaches the live demo without manual steps. A `master` commit with a failing check is not deployed. A forced deploy failure shows in the host's history and the previous version can be restored (RF-13 to RF-16).
- The health check, start-up grace and automatic restart behave as specified, including after the process is made to exit (RF-17 to RF-19).
- A request to a sleeping demo wakes it and gets an answer, and a missed reset is caught up (RF-20, RF-21).
- The README and maintainer docs are updated (RF-22, RF-23), and RNF-1 to RNF-5 are measured and recorded in `validation.md`.

## Open questions

- **OQ-1 (for the plan):** which API host. It must meet every requirement above on its free tier: it builds the project's container or Python app, runs a single instance, serves HTTPS on a free subdomain behind exactly one proxy, auto-deploys only after CI passes, has a configurable health check with a start-up grace, restarts automatically, and keeps its configuration in a repository file. The plan verifies these against the real host before choosing.
- **OQ-2 (owner, before going live):** the exact seed list (2 to 5 services, RF-5).
- **OQ-3 (for the plan):** whether Neon's free tier offers PostgreSQL 15 and a direct connection that keeps its session (RF-7, RF-9), checked against the real service.
- **Roadmap (on approval):** this spec takes number 004 in `docs/SPEC.md`. metrics-retention moves to 005, alerting to 006, postgres-test-parity to 007 and api-auth to 008.
