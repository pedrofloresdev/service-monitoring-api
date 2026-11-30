# Spec 004 - Public demo deployment

Status: implemented (2026-11-30; evidence in `validation.md`)

## Context and goal

Specs 003a to 003d made the API safe to expose as a public demo: protected seeded services, visitor caps, a single-process lock, a daily reset, rate limits and client identification behind trusted proxies. Nobody can try it yet, because it only runs locally.

Goal: run the API publicly in demo mode at a stable HTTPS address, on free tiers, so that reviewers can try it from the README without installing anything. New versions reach the demo automatically after a merge to `master` that passes CI.

Owner decisions that shape this spec:
- **Free tiers, sleeping accepted.** The demo may sleep when idle and may sometimes be unavailable. The README says so.
- **The database is Neon** (managed PostgreSQL), named by the owner. The plan chooses the API host against the host criteria below.
- **Automatic deploys** after a merge to `master` passes CI.
- **The host's free subdomain** is the public address. The trusted proxy hops equal the host's measured proxy chain: **3 on Render** (amendment 1, below).
- **Documented defaults** for every demo tunable except the proxy hops and the seeded services. The owner confirms the seeds before going live.
- **Downtime is accepted and stated.** There are no backups, no external monitoring and no paid fallback.

Clarify passes 1 (67 items) and 2 (41 items) were resolved with the owner on 2026-11-29. Their decisions are written into the requirements below. Two of them are owner decisions rather than exceptions, recorded here and in MEMORY.md:
- **Sleep gaps aren't a principle 1 violation.** No metric is invented, dropped or changed: checks that never ran don't exist. The README states that the figures cover only the time the demo was awake (RF-22).
- **The local compose password is not part of this deployment.** It stays the separately tracked principle 7 gap. The live demo never uses it.

## Amendment 1 (2026-11-29): the proxy chain on Render

T1 measured the real host. On Render's free subdomain, `X-Forwarded-For` reaches the app with **three appended entries**: `client, Cloudflare edge, Render internal proxy`. This held on 15 of 15 requests, GET and POST alike. A forged header and a second header line only add entries on the left, so the client is always the third entry from the right. The spec's original "exactly one proxy, hops = 1" would key every visitor to Render's internal address, so all visitors would share one rate-limit budget and one per-client cap. HC-3, RF-4 and the edge case now take the hops from the measured chain, which is 3 on Render. Using a header that carries the client address directly, such as `CF-Connecting-IP`, would need a change to spec 003b's client identification, and stays out of scope.

## Amendment 2 (2026-11-29): start-first deploys and a vanished lock holder

T1 and T2 found two facts that HC-5 and the original plan didn't allow for:
- **Render's free deploys are start-first.** The new instance starts, and the old one stops only once the new one passes its health check. No stop-first option exists: a deploy on a suspended service resumes the old version first.
- **Neon keeps a vanished holder's demo lock.** When a holder's network disappears without its connection closing, Neon's proxy keeps the lock for more than 21 minutes.

Spec 003d amendment 1 (approved 2026-11-29) fixes both:
- a **waiting responder** answers `/health` while a new process waits for the lock;
- **`idle_session_timeout`** on the lock connection frees a vanished holder's lock within three heartbeat intervals.

This spec now relies on them. HC-5 accepts a host that stops the old instance once the new one is healthy. RF-15 describes the handover instead of a stop-first procedure. The out-of-scope rule allows exactly this 003d change.

## Owner-approved exception to constitution principle 5

Principle 5 says nothing is configured by hand in a database console. Some Neon operations can't be done from files, so the owner approves this exception (2026-11-29), limited to **Neon account operations**:
- the one-time setup: the project, region, PostgreSQL version, database role and the direct (non-pooled) connection endpoint;
- changing the database password (RF-24);
- restoring an archived project;
- read-only inspection;
- recreating the demo database **before go-live only** (before the README link is published), for example if a seed fails RF-5 after the first deploy. A seed that left the list can't be removed afterwards (see Edge cases).

Every setting, and every later setting change, is written down in the maintainer docs (RF-24), so the setup can be recreated. The schema and the data still change only through the project's migrations and the API (RF-10). The exception goes into the constitution's "Approved exceptions" list with this spec.

## Users

- **Reviewers and recruiters** open the README link and try the API in the browser (`/docs`) or with `curl`.
- **The owner** merges PRs, sees each deploy happen, checks the demo after it, and rolls back when needed.

## User stories

- As a reviewer, I open the live URL from the README and see the seeded services and the checks stored while the demo was awake, without installing anything.
- As a reviewer, I register a service of my own and, while the demo is awake, see it checked within the demo's minimum interval. I understand from the README that it disappears at the next reset.
- As a reviewer, when the demo is asleep, the README tells me the first request may fail or take a while, and how long to wait before retrying.
- As the owner, a merged PR that passes CI reaches the demo without manual steps, and nothing that failed CI ever does.
- As the owner, no credential is ever visible in the repository, the README, CI logs or application logs.

## Definitions

- **Live demo:** the publicly reachable instance of the API, running with demo mode on.
- **Sleep:** the host stops the instance after a period without incoming requests. **Wake:** the host starts it again on the next request.
- **Deploy:** replacing the running live demo with a version built from a `master` commit. A rollback and a manual redeploy are deploys too.
- **Required checks:** the CI checks that the `master` branch protection requires (today `lint`, `format`, `typecheck`, `test` and `migrations`). The set is whatever the protection requires at the time.
- **Passing commit:** a `master` commit whose CI run, triggered by its push to `master`, finished with every required check passing. A green re-run counts.
- **Deploy failure:** the demo doesn't answer `GET /health` with 200 within 10 minutes of a deploy starting. A start that fails once (for example, waiting for the demo lock) but becomes healthy after an automatic restart within that time is not a deploy failure.
- **Credential:** a value that grants access to the live demo's resources: the Neon database, the host account, or the deploy trigger. Local development values are not credentials for this spec. These are the local compose file's database password and the `.env.example` placeholders. They remain the separately tracked principle 7 gap and are never used by the live demo.
- **Two networks:** two distinct public IPv4 addresses, for example a home connection and a mobile hotspot.

## Host criteria

The plan chooses an API host that meets all of the following on its free tier, verified against the real host before choosing:
- **HC-1:** it builds and runs the project's container (or the Python app with the project start command).
- **HC-2:** it runs exactly one instance, honours the `PORT` it provides, and doesn't set more than one worker process.
- **HC-3:** it serves HTTPS on a free subdomain, through a fixed chain of proxies in which every proxy appends one `X-Forwarded-For` entry. The client's address is therefore always at the same position from the right, equal to the chain length, which becomes the trusted proxy hops. This is verified from two networks, with a forged header and with two header lines.
- **HC-4:** the app is reachable only through that proxy chain, with no second public address that bypasses it.
- **HC-5:** a deploy stops the old instance either before starting the new one, or once the new one passes its health check (start-first), and in both cases within the demo lock wait (spec 003d RF-5a).
- **HC-6:** it has a configurable health check path with a start-up grace of at least the value in RF-18, preferably set from the repository file (HC-9).
- **HC-7:** it restarts an exited or unhealthy instance automatically, with backoff, and its logs or events show each restart.
- **HC-8:** a deploy can be triggered from CI, its own deploy-on-push can be turned off, and it keeps a deploy history with a way to redeploy an earlier version.
- **HC-9:** it reads at least the build, start and health check settings from a file in the repository.
- **HC-10:** it never bills without an explicit upgrade by the owner. A payment method on file is acceptable only on that condition.

## Functional requirements

### Address and transport
- **RF-1:** THE SYSTEM SHALL serve the live demo at the host's free HTTPS subdomain, with a certificate that `curl` accepts using its default trust store (without disabling verification). Certificate renewal is the host's responsibility.
- **RF-2:** IF a request arrives over plain HTTP, THEN THE SYSTEM SHALL NOT serve an API response over plain HTTP. It either redirects to HTTPS or refuses. The API takes no credentials, so a request body that was already sent over plain HTTP exposes nothing secret.

### Running in demo mode
- **RF-3:** THE SYSTEM SHALL run the live demo with demo mode on, through the project start command (spec 003d), as a single process in a single instance (HC-2).
- **RF-4:** THE SYSTEM SHALL configure the live demo with the code's default value for every demo tunable, with two exceptions:
  - trusted proxy hops set to the chain length measured for HC-3 (3 on Render);
  - a seed list of 2 to 5 services, confirmed by the owner before going live.

  This is a deployment rule inside 003a's allowed range of 1 to 20 seeds, not a new application limit.
- **RF-5:** Before the first deploy, every seed's URL SHALL answer its expected status code without a redirect when requested by the owner, and its `robots.txt` SHALL be checked as below. Every seeded service SHALL then pass these checks at go-live:
  - its first 3 stored checks on the live demo are UP, which means its expected status code without a redirect;
  - its `robots.txt` doesn't disallow `/`, either for all user agents (`*`) or for the user agent the checks send.

  Each seed sets a check interval of 300 s, so each seeded site receives one request every 300 s. Seeds aren't subject to the visitor minimum, so without it they would use the app's default of 60 s (found on the live demo, 2026-11-29).
- **RF-6:** WHEN the live demo is running, THE SYSTEM SHALL identify clients as spec 003b RF-8 describes, with the trusted proxy hops from RF-4. Requests from two networks count as two clients. A client-supplied `X-Forwarded-For` value doesn't change which client a request is counted as. This relies on HC-3 and HC-4. If the host serves IPv6 clients, an IPv6 client is also counted as spec 003b defines (grouped by prefix); otherwise only IPv4 is verified, and that is recorded.

### Database
- **RF-7:** THE SYSTEM SHALL store the live demo's data in a database on Neon's free tier, dedicated to the demo and empty before the first deploy. It SHALL run PostgreSQL 15, the major version of CI's PostgreSQL checks. If either version changes, this spec is amended.
- **RF-8:** THE SYSTEM SHALL connect to the database only over an encrypted connection that verifies both the server's certificate chain and its hostname. This applies to every connection, including the demo lock's own connection (spec 003d). It SHALL be achieved through parameters in the database connection string alone. Their names (not secret) are listed in the maintainer docs, and they are checked at go-live and after every credential change (RF-24). If full verification needs a certificate file, a library change or a code change, the plan stops and raises it with the owner. A connection attempt without encryption is refused, by the client settings or by the database.
- **RF-9:** THE SYSTEM SHALL use the database's direct connection endpoint, not a connection pooler that shares sessions between clients, because the demo lock (spec 003d) is a session lock. Verification: the host logs show no restart for 30 minutes while the owner's test traffic keeps the demo awake. Test traffic during the go-live checks isn't an operational keep-awake ping. If the database closes a connection from its side, for example during maintenance, the process exits and restarts (spec 003d, RF-19). That is accepted in operation. During the check, one such restart allows one repeat of the 30 minutes, and a second restart fails the check.
- **RF-10:** Schema changes SHALL reach the live database only through the project's migrations, run by the start command at startup. Data changes happen only through the API. Nothing else is changed by hand in a database console, except the Neon account operations in the exception above.

### Credentials and configuration
- **RF-11:** THE SYSTEM SHALL keep every credential only in the host's secret settings or in a CI secret. A credential SHALL NOT appear in the repository or its history, the README, CI logs, host build logs, or application logs.
- **RF-12:** THE SYSTEM SHALL keep in the repository every non-secret deployment setting the host can read from a file. That covers at least build, start, health check and the non-secret application settings (HC-9). A non-secret setting that can only be set in the host's dashboard SHALL be written down, with its name and value, in the maintainer docs (RF-24).

### Deploys
- **RF-13:** WHEN a `master` commit becomes a passing commit while it is still the head of `master`, THE SYSTEM SHALL deploy it to the live demo without manual steps. A commit that is no longer the head when its run passes, such as a late green re-run of an older commit, is never deployed automatically, so the demo can't be downgraded. An intermediate commit may be skipped when a newer one passes first. Every merge deploys, including docs-only merges, with their brief downtime (RF-15).
- **RF-14:** THE SYSTEM SHALL NOT deploy automatically a commit that isn't a passing commit. The deploy trigger is defined in a workflow file in the repository. It runs only after the required checks pass, and it is not itself a required check. The host's own deploy-on-push is turned off (HC-8), and that setting is recorded in the maintainer docs. A pull request, a fork or a branch other than `master` can never trigger a deploy or read the deploy credential. The owner MAY manually deploy the current `master` head if it is a passing commit (this is how the first deploy happens), redeploy the live commit, or roll back under RF-16. A manual deploy never puts a commit that isn't a passing commit on the demo. If the head's run fails, the demo keeps the last commit deployed, even if an intermediate passing commit was skipped, until a fixing PR passes.
- **RF-15:** WHILE a deploy replaces the running version, at most one instance SHALL ever run demo mode. The new instance waits for the demo lock, answering only `/health` (spec 003d RF-5a), until the host stops the old one, which releases the lock as it stops (HC-5). Requests that reach the new instance before it holds the lock get 503 with `Retry-After`. The demo is unavailable, or answers 503, for about one start-up during each deploy. That is accepted.
- **RF-16:** IF a deploy failure occurs (see Definitions), THEN it SHALL be visible to the owner in the host's deploy history or logs. The demo stays unavailable until the owner rolls back or a fixing PR is deployed. A rollback goes to the **last healthy commit**: the last commit that answered `GET /health` with 200 on the demo. It is allowed only if the failing commit adds no migration file compared with it, checked from the git history. Otherwise the new schema may already be applied, so the fix goes forward through a PR.

### Health and restarts
- **RF-17:** THE SYSTEM SHALL use `GET /health` as the host's health check. An instance that fails it is restarted automatically, using the host's probe settings, which are recorded in the maintainer docs.
- **RF-18:** WHILE an instance is starting, THE SYSTEM SHALL NOT mark it failed or restart it, for a grace of at least 180 s. This is 003d's derived start-up bound with the default lock settings. The maintainer docs SHALL state that the grace must grow if the lock wait or lock timeout settings grow. If the grace can only be set in the host's dashboard, its value is recorded in the docs and checked at go-live.
- **RF-19:** IF the process exits, for any reason, THEN the host SHALL start it again automatically, with backoff (HC-7). A failure that repeats on every start makes the demo unavailable, as in RF-16. Examples are failing migrations, a seed that doesn't resolve to a public address, or an invalid setting. The owner notices it through the check in RNF-5.

### Sleep and wake
- **RF-20:** WHEN a request arrives while the live demo sleeps, the host SHALL wake it. The request gets either the real answer or the host's own waiting or error response. In a normal wake, where no earlier instance still holds the demo lock and no reset is due, `GET /health` SHALL answer 200 within 60 s of the first request. A wake that also runs a missed reset (RF-21; 003c runs it before serving) may take up to 60 s longer, which is 003c's reset bound.
- **RF-21:** WHEN the live demo wakes, THE SYSTEM SHALL behave as specs 003a and 003c define for a startup: checks resume, and a reset missed while it slept runs at wake time. No check is invented for the time it slept (constitution principle 1).

### Documentation
- **RF-22:** THE SYSTEM SHALL document the live demo in a README section that states:
  - the live URL and a link to its interactive docs;
  - what demo mode means for a visitor: protected seeded services, visitor limits, the rate limits, and the reset schedule taken from the deployed settings;
  - that the demo runs on free tiers and may sleep. If the first request after sleeping fails, retry after about the measured wake time (RNF-3). It may also be temporarily unavailable;
  - that status and uptime figures cover only the time the demo was awake, and that a reset missed while asleep runs when the demo wakes;
  - that visitors should not enter personal data, and that visitor services are removed at the next reset;
  - that the host's infrastructure may log client addresses, which the application itself never stores or logs (spec 003b RF-12), and that the database sees only the host, not the client;
  - how to run the same demo locally instead, against a local PostgreSQL.
- **RF-23:** The README link to the live demo, and the measured figures it states, SHALL be published only after the go-live checks in the completion criteria pass, including the disruptive ones. They are added in a separate docs PR, whose deploy gets the RNF-5 check like any other.
- **RF-24:** THE SYSTEM SHALL document the deployment for maintainers, covering:
  - the one-time Neon setup, with every setting;
  - the host setup, and every setting that can only be set in the dashboard;
  - the names (never the values) of the credentials and where they live;
  - how a deploy is triggered;
  - how to roll back, including the same-migration-files rule and how to check it from the git history;
  - the check after a deploy (RNF-5);
  - how to replace a leaked credential: change it at its source, update the secret, redeploy, then re-check the connection parameters (RF-8). The short outage in between is accepted;
  - how to pause the demo in the host, for example if a seeded site starts forbidding automated requests;
  - when to repeat the disruptive go-live checks and the client identification check (RF-6): after a change of host, or any change the host announces to its proxy or domains. Not after ordinary deploys.

## Non-functional requirements

- **RNF-1 (Cost):** the live demo costs nothing per month. The plan estimates monthly use against each free limit: host hours, Neon compute hours (Neon stays awake while the host is awake), Neon storage, and outbound traffic. It also estimates how fast the stored checks grow, since they are never deleted until the metrics-retention spec. If storage nears its limit first, the owner decides.
- **RNF-2 (Latency while awake):** after one warm-up request, 20 sequential `GET /api/v1/status` requests from the owner's machine have a 95th-percentile response time under 1 s. This is measured before the RF-6 rate-limit check, at least one general window apart, so that neither affects the other. The host and the database are in the same region where the free tiers allow choosing, otherwise the closest available. The regions are recorded. If the target is missed, the result is recorded and the owner decides.
- **RNF-3 (Wake time):** the time from a request to a sleeping demo until `GET /health` returns 200 is measured three times with no reset due, and once with a missed reset due. Sleep is confirmed by the host's status or logs, with the database also suspended. Each value is recorded, and the README states the largest as "up to about N s".
- **RNF-4 (No app regression):** the deployment changes no API behavior. The test suite and the API schema document are unchanged, and every repository change passes the required checks. A change to the container files or the deployment configuration is listed in the plan's "Approvals needed" (AGENTS.md: Docker and deploy config are ask-first).
- **RNF-5 (Check after a deploy):** after each deploy, the owner checks that these respond on the live URL. This is a manual step, not a gate. If it fails, the owner rolls back (RF-16).
  - `GET /health` returns 200;
  - `GET /api/v1/status` lists the seeded services;
  - `GET /` shows the demo notice.
- **RNF-6 (Resources):** the plan measures memory and CPU use of the live demo on the free instance while checks run, and confirms they fit the instance's limits with the default caps.

## Edge cases

All of these are accepted behavior. The ones that need action are covered by the requirements above.

- **Sleep in the middle of a check or a metric write.** The check is lost and never invented. A reset cut off by sleep is rolled back by the database and caught up at wake (spec 003c).
- **An instance killed without closing its database connection.** A normal kill closes the connection, and the lock is free at once (measured in T2). If the network disappears instead, Neon's proxy keeps the session alive (more than 21 minutes in T2), but spec 003d RF-6a ends it within three heartbeat intervals (30 s by default, measured 26 s). If the new start's lock wait runs out first, RF-19 starts it again; that is a deploy failure only past the 10-minute limit. RF-20's 60 s target doesn't apply to this case.
- **The database is suspended when the API wakes.** The first connection is slower. It still fits within the start-up grace (RF-18), and RF-20's target includes it.
- **The database drops connections while the demo runs.** The lock heartbeat fails and the process exits (spec 003d), and RF-19 restarts it. Committed visitor data is kept, after a deploy too.
- **A reset is missed while asleep.** It runs at the next wake (RF-21).
- **A free-tier limit is reached, or Neon archives the inactive project.** The demo is unavailable until the limit resets or the owner restores it. This is stated in the README and maintainer docs. There is no paid fallback.
- **A seeded site starts failing or blocks the checks.** The demo shows it as DOWN with real data. The owner may replace the seed through a PR. A seed removed from the list stays as a protected ordinary service (spec 003a RF-6), because no safe removal path exists while demo mode is on: switching demo mode off on the live database would leave it unprotected. This is a known gap for a future spec. If the site starts forbidding automated requests, the owner pauses the demo (RF-24) until that spec exists.
- **A seed's DNS answer is temporarily not public at start-up.** Spec 003a refuses to start, and RF-19 retries with backoff until it resolves.
- **The host's proxy chain differs from HC-3, or changes after go-live.** RF-6 fails its check, and the deployment must not go live (or must be fixed) until the hops match the measured chain; the owner amends this spec. After go-live, a shorter chain would let a client forge the entry counted as its address and escape its limits, and a longer chain would give every visitor the same address (one shared budget). Either change that the owner doesn't notice is an accepted risk, covered by the re-check rule in RF-24.
- **Visitors misuse the demo** to probe third parties, or enter personal data. The guarantees are the existing ones (specs 002, 003a, 003b): URL safety, caps, the minimum interval and rate limits. Visitor data is gone at the next reset.
- **The clock jumps after a wake.** This is handled by spec 003c.
- **Migrations fail partway, or a rollback would cross a migration.** Covered by RF-16: roll back only to a commit with the same migration files, otherwise fix forward.
- **Changing the database password.** Between changing it in Neon and the redeploy, new connections fail, the lock heartbeat fails and the process restarts until the new secret is deployed. This short outage is accepted (RF-24).
- **Database time zone.** The plan verifies that the database session uses UTC, as CI does.

## Out of scope

- A custom domain, a CDN, or any proxy beyond the host's own.
- Paid tiers, an always-on instance and keep-awake pings. If the app's own checks and database connection happen to keep the host awake, that's fine as long as use stays within the free limits (RNF-1).
- Backups and restore of the demo database. Its data is disposable.
- External uptime monitoring or alerting for the demo.
- More than one instance, scaling, a staging environment and preview deploys per PR.
- Any change to API behavior or to the demo features of specs 003a to 003d, except spec 003d amendment 1 (the waiting responder and the lock connection's idle session timeout), made for this deployment. That includes how the status and uptime figures treat sleep gaps.
- The local compose file's hardcoded database password (the separately tracked principle 7 gap).
- Authentication for writes (roadmap api-auth).

## Completion criteria

Go-live checks run on the live demo before the README link is published (RF-23). The first deploy is a manual deploy of the current `master` head, a passing commit, by the owner (RF-14). The one disruptive check, a deliberately failing deploy, runs once with the owner's explicit OK at the time, and is repeated only when RF-24 says so. Its invalid setting is applied in the host's dashboard, never committed to the repository, so no deliberately broken commit enters `master`. The missed-reset wake measurement (RNF-3) needs the demo asleep across a reset slot, so it can be taken only once per day. Items that can only be checked after the merge are marked NOT YET VERIFIABLE in `validation.md` until done. The spec becomes "implemented" only when all of them are done, and each disruptive check is recorded there with its date and the owner's OK.

- The live demo answers at the host's free HTTPS subdomain with demo mode on, the code defaults, the hops from RF-4 and the confirmed seeds, each passing RF-5. `curl` accepts the certificate, and plain HTTP serves no API response (RF-1 to RF-5).
- From one network, the general rate limit is reached, while the second network still gets 200. A forged `X-Forwarded-For` from the first network doesn't escape the limit. IPv6 is checked too if the host serves it (RF-6). HC-4 is shown from the host's documentation, plus a request to any alternate hostname the host gives, which must not reach the app.
- The database is a dedicated Neon free-tier database on PostgreSQL 15:
  - the connection string carries the verification parameters (certificate chain and hostname), and a connection without encryption is refused;
  - the direct endpoint is used, and the host logs show no restart for 30 minutes under test traffic;
  - the schema matches the migrations, and the session time zone is UTC (RF-7 to RF-10).
- No credential value appears in the repository history, the README, CI logs or host build logs. This is checked by searching them for the real secret values, which the owner holds, and for database connection strings. The deploy credential is readable only by `master` push runs in this repository. Non-secret settings are in the repository, or recorded in the maintainer docs when only the dashboard allows them (RF-11, RF-12).
- A merged PR reaches the live demo without manual steps once its push run passes. The deploy trigger's configuration and run logs show that a PR run never deploys and that a `master` deploy starts only after the required checks pass and only for the current head. The host's deploy-on-push is off. During a deploy, the new instance answers `/health` while it waits and takes the lock only after the old one has stopped, so the logs never show two holders (RF-13 to RF-15).
- A deliberately failing deploy, made by setting one invalid non-secret demo setting (spec 003d then refuses to start and exits with status 1), shows the following:
  - the failure is visible in the host's history or logs;
  - the host restarts the process automatically with backoff;
  - restoring the setting brings the demo back. No migration is involved, and the database is untouched (RF-16, RF-19).
- A rollback through the host's history works: the owner rolls the healthy demo back to the previous healthy commit (one with the same migration files), checks RNF-5, then redeploys the head (RF-16, HC-8).
- The health check uses `/health` with a grace of at least 180 s (RF-17, RF-18).
- A request to a sleeping demo wakes it. `/health` answers within 60 s in a normal wake, and within 120 s in a wake with a missed reset, which runs at wake (RF-20, RF-21).
- The README section and the maintainer docs are complete (RF-22 to RF-24), and the constitution lists the principle 5 exception.
- RNF-1 to RNF-6 are measured or estimated, and recorded in `validation.md`.

## Open questions

- **OQ-1 (for the plan):** which API host meets HC-1 to HC-10. If none meets all of them on a free tier, the plan stops and raises it with the owner.
- **OQ-2 (owner, before going live):** the exact seed list (2 to 5 services passing RF-5).
- **OQ-3 (for the plan):** confirm against the real service, on a scratch Neon database, the following:
  - Neon's free tier offers PostgreSQL 15, a direct endpoint, full certificate verification and a UTC session;
  - the demo lock works through Neon's proxy: the session advisory lock and the heartbeat's lock query;
  - how long the lock takes to be released after a client holding it is killed without closing its connection. If that is longer than the lock wait, the plan stops and raises it with the owner;
  - Neon's free limits (RNF-1).
- **Roadmap (on approval):** this spec takes number 004 in `docs/SPEC.md`. metrics-retention moves to 005, alerting to 006, postgres-test-parity to 007 and api-auth to 008. Only `docs/SPEC.md`, MEMORY.md and the README are updated. Approved specs keep their old references as history.
- **Known gap (future spec):** a safe way to retire a seed from the live demo while demo mode stays on.
