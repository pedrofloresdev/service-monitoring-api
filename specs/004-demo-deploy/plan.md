# Plan - 004 Public demo deployment

Spec: [spec.md](spec.md) (approved 2026-11-29). Branch: `feature/004-demo-deploy`.

## 0. Measurements and facts (2026-11-29)

### Measured locally (throwaway database `probe004` on the compose PostgreSQL 15, dropped afterwards; image built from `master` at `c078d8d`)

| Probe | Result |
|---|---|
| Start-up to `/health` 200, demo mode on, 1 CPU, warm local database, first start (reset at first start) | 4.5 s |
| Same, restart, 1 CPU | 3.6 s |
| Same, restart, **0.1 CPU, 512 MB** (Render free size), polled from outside the container, 3 runs | **21.7 s, 24.9 s, 24.2 s** |
| 0.1 CPU restart with a reset due (`demo_state` moved back 2 days) | 23.2 s (the reset itself took about 0.1 s on this small data set) |
| Where the 0.1 CPU time goes | migrations child process about 10 s, then app import and lifespan about 8 s |
| Memory after start-up, 0.1 CPU | 63 to 83 MB of 512 MB |
| Image size | 291 MB; `/app` holds 3.7 MB (`.dockerignore` already excludes `.git`, `.venv`, caches) |
| CA bundle in the image (`python:3.11-slim`) | `/etc/ssl/certs/ca-certificates.crt` present (297 certificates) |
| libpq bundled with `psycopg2-binary` 2.9.11 | version 17.6 (`170006`) |
| Default certificate directory of the bundled OpenSSL | `OPENSSLDIR: "/host/tmp/libpq.build/ssl"`, the wheel's build path, which doesn't exist in the image. **So `sslrootcert=system` finds no CAs.** The connection string must name the bundle file explicitly. |
| Candidate seeds, requested with the check client's user agent (`python-httpx/0.28.1`) | `https://example.com/` 200, `https://www.python.org/` 200, `https://www.iana.org/` 200, `https://www.postgresql.org/` 200, `https://fastapi.tiangolo.com/` 200, none redirecting, and no `robots.txt` disallows `/` for `*` or for that agent (python.org disallows only two named crawlers). `https://www.wikipedia.org/` answers **403** to that agent, so it is excluded. |

Polling from inside the limited container (an earlier attempt) ran `python` in the same CPU budget and doubled the time to 51 s. That number is discarded.

### Verified on Render (T1, 2026-11-29, throwaway service `http-https-echo-37`)

| Check | Result |
|---|---|
| HTTPS, `curl` without `-k` | 200, certificate verified (`ssl_verify_result 0`) |
| Plain HTTP | 301 to the HTTPS URL |
| `X-Forwarded-For` shape | `client, Cloudflare edge, Render internal`: 3 entries on 15 of 15 requests (GET and POST); the third from the right was always the probing machine's public address. A forged header and a second header line only add entries on the left. So hops = 3 (spec amendment 1). |
| HC-4 | the hostname resolves only to Cloudflare addresses (`216.24.57.x`, via `*.cdn.cloudflare.net`) |
| IPv6 | no AAAA record for the service hostname; IPv6 not served (and the probing network has none) |
| Second network (mobile data) | `172.59.185.91, 104.23.209.32, 10.29.119.147`: again 3 entries, the client third from the right |
| HC-5 (stop-first) | **no stop-first order exists.** Image changed while suspended, then Resume: the old deploy (tag 37) came back. Manual deploy while suspended: Render resumed the old version first, then deployed tag 38 start-first. Resolved by 003d amendment 1 (D3). |
| Region, card | Virginia (US East). Owner to confirm the card question at go-live (HC-10). |
| Wake after 17 minutes idle (echo image) | first request 13.3 s (200, held by Render, no error page); the next one 0.14 s. With the app's measured start-up (about 23 s at 0.1 CPU against Neon), a total of about 35 to 40 s is expected (RF-20: 60 s). |
| Resume after suspend | first request 12.2 s |

### Verified on Neon (T2, 2026-11-29, scratch project, aws-us-east-1)

| Check | Result |
|---|---|
| Version, time zone | PostgreSQL 15.20; `timezone` GMT (UTC) |
| Endpoint | direct (no `-pooler`), host `ep-…c-15.us-east-1.aws.neon.tech` |
| TLS | `verify-full` with `sslrootcert=/etc/ssl/certs/ca-certificates.crt` connects; an unrelated CA file, `sslrootcert=system` and `sslmode=disable` are all refused. The compute's `pg_stat_ssl` shows no TLS because TLS ends at Neon's proxy. |
| 003d lock connection | startup `options` (`-c tcp_keepalives_*`) accepted; `pg_try_advisory_lock` and the heartbeat query work |
| Full start-up of the demo against Neon, 0.1 CPU, first start with all migrations | `/health` 200 after 23.2 s |
| Holder killed with SIGKILL | lock free at once |
| Holder's network silently dropped (iptables) | app exited after 5 s (heartbeat), but **Neon kept the lock for more than 21 minutes** (the session sat idle on the compute). With `idle_session_timeout=30s` on the lock connection, the lock was free 26 s after the drop. This led to 003d amendment 1, RF-6a. |
| Free limits | see §5 (owner to confirm in the console at go-live) |

### Desk research (official docs, 2026; verified on the real services in T1 and T2)

- **Render free web service:**
  - spins down after 15 minutes without incoming requests and wakes on the next request;
  - 0.1 CPU, 512 MB, 750 free instance hours per month per workspace;
  - deploys from a Dockerfile or from a public image;
  - `healthCheckPath` can be set in `render.yaml`;
  - a new instance that fails its health checks for 15 minutes cancels the deploy;
  - Render may restart free instances at any time;
  - the API has `POST /v1/services/{id}/suspend`, `/resume`, and `/deploys` (with `imageUrl` for image-backed services).
  - **Deploys are zero-downtime: the new instance starts before the old one stops.** Only services with a persistent disk are stop-first, and free services can't have one.
- **Koyeb free instance:**
  - sleeps after 1 hour idle, and the idle time can't be changed;
  - wakes from a snapshot ("light sleep"), so the process is frozen rather than restarted;
  - the health check grace is at most 300 s;
  - blue-green deploys with no stop-first option (staff answer in Koyeb's forum).
- **Fly.io:** has a stop-first strategy (`strategy = "immediate"`), but no free tier for new organizations. It bills usage, so it fails HC-10.
- **Google Cloud Run:** also starts the new revision first, and it needs a billing account without a hard spending cap, so it fails HC-10.
- **Neon free plan:**
  - 100 CU-hours of compute per project per month, and 1 GB of storage per project;
  - scale-to-zero after 5 minutes idle, which can't be disabled;
  - no overage billing: writes fail at the storage cap;
  - supported versions include 15 (15.15 in December 2025).

**Consequence:** no free host found is stop-first, which the original HC-5 required. On a start-first host, a deploy deadlocks with the demo lock. The new instance waits for the lock before it serves anything, while the old one is stopped only once the new one is healthy. T1 confirmed this on Render, and spec 003d amendment 1 resolves it with a waiting responder (D3).

## 1. Decisions

| # | Decision | Discarded alternative | Why |
|---|---|---|---|
| D1 | **Host: Render**, free web service, image-backed (OQ-1). HC-3 holds with a fixed 3-proxy chain (Cloudflare, Render load balancer, Render internal proxy), so hops = 3 (spec amendment 1). | Koyeb (blue-green with no way to suspend in between; a snapshot wake freezes the process, so every wake becomes a lock-heartbeat exit and restart); Fly.io and Cloud Run (fail HC-10). | Render meets HC-1 to HC-4 and HC-6 to HC-10 by its docs, and HC-5 by the suspend procedure (D3). It stops and restarts the process on spin-down, so every wake is a clean start (RF-21). |
| D2 | **The deploy workflow builds the image and pushes it to GitHub Container Registry (public, tagged with the commit SHA). Render runs that image.** | Render builds from the repository on each deploy. | With stop-first, Render's build (several minutes on free) would happen during the downtime. A prebuilt image limits the downtime to pull plus start (RF-15: "about one start-up"). An immutable tag per commit also makes a rollback exact (RF-16). |
| D3 | **Start-first handover (spec 003d amendment 1):** the release job triggers a Render deploy of the new image. Render starts the new instance, whose waiting responder answers `/health` while it waits for the demo lock. Render then stops the old instance, which releases the lock as it stops, and the new one takes over. | Stop-first by suspend, set image, resume (T1: a deploy on a suspended service resumes the old version first, and resuming after an image change restarts the old deploy, so no stop-first order exists on Render's free tier). | Render is start-first with no stop-first option (T1). 003d's waiting responder makes that safe without suspending. Only one process ever holds the lock, and the switch costs one start-up of 503s. |
| D4 | **The deploy trigger is a separate workflow** (`deploy.yml`) on `workflow_run` of `CI`, plus `workflow_dispatch` for the owner. | A deploy job inside `ci.yml`. | A separate workflow can't be confused with a required check (RF-14), and its permissions and secrets are isolated from PR runs. `workflow_run` fires only after the whole CI run has finished. |
| D5 | **Gate logic lives in pure, tested functions** in `tools/deploy_rules.py`. A thin CLI, `tools/render_deploy.py`, calls Render's API with `httpx` (already a dependency). | Inline shell in YAML. | Constitution principle 4 (logic tested first) and strict typing (principle 8). Shell in YAML can't be unit-tested. |
| D6 | **Database:** Neon free, AWS region close to the owner (UTC-6), so us-east-1 (N. Virginia), with Render's `virginia` region. PostgreSQL 15, direct endpoint, compute fixed at 0.25 CU. | The pooled endpoint; autoscaling up to 2 CU. | The direct endpoint is required by RF-9. A fixed 0.25 CU stretches the 100 CU-hours to 400 awake hours a month (RNF-1). The region is listed in Approvals needed for the owner to confirm. |
| D7 | **RF-8 through the connection string alone:** `?sslmode=verify-full&sslrootcert=/etc/ssl/certs/ca-certificates.crt&channel_binding=require`. | `sslrootcert=system` (doesn't work with the bundled OpenSSL, see §0); a code change. | Both the app's engine and the demo lock's own connection pass the URL's query parameters through to libpq: SQLAlchemy does, and so does 003d's `connect_kwargs`, which copies `url.query`. No code change is needed. |
| D8 | **Non-secret settings in `render.yaml`.** `DATABASE_URL` is declared `sync: false`, so its value is entered once in Render's dashboard. Blueprint auto-sync is turned off. | Auto-sync on. | An auto-synced Blueprint change would redeploy on push, before CI has passed. With it off, the owner syncs a `render.yaml` change manually after its merge has passed CI. The resulting deploy is a normal start-first handover (RF-12, RF-14). |
| D9 | **Live checks are scripted** in `tools/live_checks.py` (smoke, latency, wake, rate limit). | Manual `curl`. | The checks are repeatable, the evidence is exact for `validation.md`, and the logic is testable with a mock transport. |
| D10 | **The README link and figures go in a second, docs-only PR** after the go-live checks (RF-23). The implementation PR adds the README section with a placeholder notice, without the link. | One PR. | The spec requires it. The figures come from the live demo. |

## 2. Files

| File | New or changed | Responsibility | RF |
|---|---|---|---|
| `tools/deploy_rules.py` | new | Pure functions: the deploy gate decision, the latest-head check, the rollback rule (migration file sets), and Render deploy status classification. | RF-13, RF-14, RF-16 |
| `tools/render_deploy.py` | new | CLI used by the workflow. Subcommands: `deploy <sha>` triggers a deploy of the commit's image (§3.1) and waits up to 10 minutes for live and healthy; `status` prints the live image. Timeouts come from environment variables with defaults (principle 3). Its errors never print the API key or URLs with credentials. | RF-13 to RF-17 |
| `tools/live_checks.py` | new | CLI. `smoke` (RNF-5); `latency` (RNF-2: one warm-up, then 20 sequential requests, p95); `wake` (RNF-3: time from the first request to `/health` 200); `ratelimit` (RF-6: requests until 429, prints `Retry-After`, with an optional forged `X-Forwarded-For`); `seeds` (RF-5: status without a redirect, plus `robots.txt` for `*` and the check user agent). | RF-5, RF-6, RF-20, RNF-2, RNF-3, RNF-5 |
| `tests/test_deploy_rules.py`, `tests/test_render_deploy.py`, `tests/test_live_checks.py` | new | Unit tests, with `httpx.MockTransport` for the API calls. No network access. | all of the above |
| `.github/workflows/deploy.yml` | new | Gate, then build and push the image, then release through the `demo` environment (§3.1). Actions pinned by SHA, as in `ci.yml`. | RF-11, RF-13 to RF-16 |
| `render.yaml` | new | Blueprint: one web service, `runtime: image`, `plan: free`, `region: virginia`, `healthCheckPath: /health`, `numInstances: 1`. Non-secret environment: `DEMO_MODE=true`, `DEMO_TRUSTED_PROXY_HOPS=3`, `WEB_CONCURRENCY=1`, `DEMO_SEED_SERVICES` (owner-confirmed list), `DATABASE_URL` `sync: false`. | RF-3, RF-4, RF-12, RF-17 |
| `Dockerfile` | unchanged | Render ignores `HEALTHCHECK` and uses `healthCheckPath`. The start command and `PORT` handling are already right (003d). | RF-3 |
| `docs/deployment.md` | new | Maintainer docs (RF-24), section by section as the spec lists them. Also: the Render and Neon dashboard-only settings with their values, the GitHub environment and secret names, the manual Blueprint sync after a merge that changes `render.yaml`, and the manual deploy and rollback runs of `deploy.yml`. | RF-12, RF-18, RF-24 |
| `README.md` | changed | New "Live demo" section (RF-22). The URL and wake figure are filled in by the second PR (D10). The "Running a public demo" section points to `docs/deployment.md`. | RF-22, RF-23 |
| `docs/architecture.md` | changed | New §12 "Public demo deployment (spec 004)": the deploy pipeline diagram, the start-first handover through 003d's waiting responder, and the TLS parameters. Trade-offs in §13 (renumbered): sleeping, the downtime per deploy, seed retirement. | RF-24 |
| `docs/constitution.md` | changed | Adds the principle 5 exception to "Approved exceptions" (spec 004, 2026-11-29), worded as in the spec. | exception |
| `docs/SPEC.md` | changed | Scope line for 004. | |
| `.env.example` | changed | A commented example of the Neon URL form with the TLS parameters, with placeholders only. | RF-8, RF-11 |
| `specs/004-demo-deploy/validation.md` | new | Evidence. | all |

No new dependency: `httpx` is a runtime dependency already, and `gh` and Docker are on GitHub's runners. No schema change and no change to the application code.

## 3. Algorithms

### 3.1 Deploy workflow (`deploy.yml`)

```
on:
  workflow_run: workflows [CI], types [completed]
  workflow_dispatch: inputs sha (required), reason (deploy | rollback)
permissions: none at the top level; each job asks for its own
concurrency: group "deploy-demo", cancel-in-progress false
  # one runs, at most one waits; a newer waiting run replaces an older one

job gate (permissions: contents read; no secrets):
  run tools.deploy_rules.gate with the event fields:
    automatic: event == "push", conclusion == "success", head_branch == "master",
               head_repository == this repository, head_sha == current master head (read via API)
    manual:    the actor is the owner; sha is a passing commit (its push-event CI run concluded
               success); for a rollback, rollback_allowed(failing = live sha, target = sha)
  output: deploy=true|false, sha, reason   # a skip is logged with its reason and exits 0

job build (needs gate, if deploy; permissions: contents read, packages write):
  checkout sha; docker build; push ghcr.io/<owner>/service-monitoring-api:<sha>
  # the package is public, so Render pulls it without a credential

job release (needs build; environment "demo", restricted to master;
             secret RENDER_API_KEY, variable RENDER_SERVICE_ID):
  re-check that sha is still the master head (automatic runs only)  # RF-13: no downgrade
  python -m tools.render_deploy deploy <sha>:
    POST /v1/services/{id}/deploys {imageUrl: ghcr.io/...:<sha>}
      # Render starts the new instance; its waiting responder (003d RF-5a) answers /health,
      # Render stops the old one, the lock passes over, the new one migrates and serves
    poll the deploy until "live" or failed (timeout 10 min from the start)
    poll https://<service>.onrender.com/health until 200 (within the same 10 minutes)
    on a timeout or failure: exit 1 with the stage name   # visible in Actions and Render (RF-16)
```

A failed new instance never takes over: Render cancels the deploy after 15 minutes of failed health checks and keeps the old instance. With the waiting responder, a new instance that can't get the lock passes the health check while it waits and then exits. Render then sees it unhealthy and restarts it, and the old one keeps serving until the deploy is cancelled. Either way the failure is visible in the deploy history (RF-16).

### 3.2 Pure rules (`tools/deploy_rules.py`, tests first)

```
gate(event: RunEvent, master_head: str, repo: str) -> Decision(deploy: bool, reason: str)
  # reasons: "not a push", "not master", "fork", "ci failed", "superseded by <sha>", "ok"

passing_commit(runs: list[CiRun], sha: str) -> bool
  # true if any run for sha with event "push" on master concluded "success" (a re-run counts)

migration_files(tree_listing: str) -> frozenset[str]
  # parses `git ls-tree --name-only <sha> migrations/versions/`

rollback_allowed(failing: frozenset[str], target: frozenset[str]) -> bool
  # allowed only if failing has no file that target lacks (RF-16)

classify_deploy(status: str) -> "pending" | "live" | "failed"
  # maps Render's deploy statuses; an unknown status counts as pending until the timeout
```

### 3.3 Go-live order (completion criteria, run in T8 and T9)

1. **Before the first deploy:** `live_checks seeds` on the owner's list (RF-5, part 1). Neon setup checks:
   - PostgreSQL 15;
   - the direct endpoint;
   - `SHOW timezone` is UTC;
   - TLS: the URL with `sslmode=verify-full` connects, and the same URL with `sslmode=disable` is refused.
2. **First deploy:** the owner runs `deploy.yml` manually for the `master` head (RF-14).
3. **Health and seeds:** `live_checks smoke` (RNF-5). The first 3 stored checks of each seed are UP (RF-5, part 2). If a seed fails, recreate the database (allowed before go-live) and repeat.
4. **Transport:**
   - `curl` over HTTPS with no `-k` succeeds, and plain HTTP gives a redirect or refusal (RF-1, RF-2);
   - HC-4: Render's docs, plus no other hostname answering.
5. **Latency:** `live_checks latency` (RNF-2). Then wait at least one general window (60 s).
6. **Client identification:** confirm the chain is still 3 entries (the echo of a request header isn't available on the real app, so this is done with a throwaway echo service in the same region, or by re-running T1's probe). Then `live_checks ratelimit` from network A until 429, while network B gets 200. Then from A with a forged `X-Forwarded-For`: still 429. IPv6 too if Render serves it (RF-6).
7. **30-minute run:** with test traffic (`live_checks smoke` every 2 minutes), the Render events show no restart (RF-9).
8. **Wake, three times:** idle more than 15 minutes, confirm the instance stopped (Render events) and Neon suspended (Neon console, read-only), then `live_checks wake`. Once more across 00:00 UTC for a wake with a reset due (RNF-3, RF-20, RF-21).
9. **Rollback:** `deploy.yml` manual rollback to the previous healthy commit, then `smoke`, then redeploy the head (RF-16, HC-8).
10. **Disruptive check (owner's OK at the time):** in Render's dashboard, set `DEMO_RATE_GENERAL_LIMIT=abc`, which redeploys. Observe:
    - the start refused with exit status 1;
    - restarts with backoff in Render's events;
    - the deploy marked failed.

    Then restore the setting the same way, and `smoke` passes (RF-16, RF-19).
11. **Credential search:** search the repository history (`git log -p --all`), the README, the Actions logs (downloaded) and Render's build and deploy logs for the Neon password, the Render API key and `neon.tech` URLs. Zero hits (RF-11).
12. **Second PR:** the README link plus the figures from steps 5 and 8. After its deploy, `smoke` (RF-23).

## 4. Configuration and state

| Where | Name | Value | Secret? |
|---|---|---|---|
| Render (`render.yaml`) | `DEMO_MODE` | `true` | no |
| Render (`render.yaml`) | `DEMO_TRUSTED_PROXY_HOPS` | `3`, the chain measured in T1 (spec amendment 1) | no |
| Render (`render.yaml`) | `WEB_CONCURRENCY` | `1`, set explicitly so a platform default can't break 003d | no |
| Render (`render.yaml`) | `DEMO_SEED_SERVICES` | 2 to 5 seeds confirmed by the owner (OQ-2; the candidates in §0) | no |
| Render (dashboard, `sync: false`) | `DATABASE_URL` | `postgresql://<role>:<password>@<direct-host>/<db>?sslmode=verify-full&sslrootcert=/etc/ssl/certs/ca-certificates.crt&channel_binding=require` | **yes** |
| Render (dashboard only) | Blueprint auto-sync off; health check grace = Render's deploy window (15 min) | recorded in `docs/deployment.md` | no |
| GitHub environment `demo` (deployments limited to `master`) | `RENDER_API_KEY` | Render API key | **yes** |
| GitHub environment `demo` | `RENDER_SERVICE_ID`, `DEMO_BASE_URL` (variables) | the service id and `https://<name>.onrender.com` | no |
| Neon (console, exception) | project, region `aws-us-east-1`, PostgreSQL 15, role, compute fixed at 0.25 CU, direct endpoint | recorded in `docs/deployment.md` | the password is |
| `tools/render_deploy.py` (environment, with defaults) | `DEPLOY_SUSPEND_TIMEOUT_SECONDS=120`, `DEPLOY_LIVE_TIMEOUT_SECONDS=600`, `DEPLOY_POLL_SECONDS=10` | tunables, principle 3 | no |

Every other demo tunable stays at its code default (RF-4). No database schema change.

## 5. RNF-1 estimates (rechecked in T9 against real use)

| Limit | Free allowance | Estimate | Margin |
|---|---|---|---|
| Render instance hours | 750 per month | at most 744 even if awake all month | fits |
| Neon compute | 100 CU-hours | 0.25 CU × awake hours. While Render is awake, Neon is too, because of the heartbeat every 10 s. | about 400 awake hours a month (13 h a day) before the limit |
| Neon storage | 1 GB | seeds: 5 × 288 checks a day at most, about 200 bytes with index, about 0.3 MB a day while awake, about 105 MB a year at most; visitor data is deleted at each reset | fits for years, before metrics retention (spec 005) |
| Outbound traffic | Render 100 GB; Neon 5 GB | checks are small HEAD or GET requests; API responses are small | fits |

If use approaches the Neon compute limit, the demo becomes unavailable until the month resets. That is accepted by the spec.

## 6. Test strategy

- **Automated, tests first (principle 4):**
  - `deploy_rules`: every gate reason, a re-run counting as passing, superseded commits, forks, PR events, the rollback rule with added, removed and equal migration files, and unknown deploy statuses.
  - `render_deploy`: one deploy call with the commit's image, then polling with timeouts. A failed deploy exits with the stage name. Errors contain no key (asserted), and an HTTP error from the API is reported without its headers.
  - `live_checks`: the p95 computation, the wake timer with a fake clock, the rate-limit loop stopping at 429, and seed checks (redirect, robots rules for `*` and for the agent).
  - All of these use `httpx.MockTransport`. Coverage stays above the floor, and mypy strict covers `tools/`.
- **Workflow:** `deploy.yml` is checked against the real repository:
  - a PR run shows the gate skipped with "not a push";
  - a `master` merge shows the deploy;
  - a manual run with a non-passing SHA is refused.
- **Live, manual, with evidence in `validation.md`:** the go-live order in §3.3.
- **No regression (RNF-4):** the application code is unchanged, the OpenAPI snapshot test still passes, and the five CI checks pass.

## 7. Tasks preview (detailed in `tasks.md`)

1. **T1: verify Render** (owner creates the account; throwaway service from a public echo image):
   - HC-2 to HC-5, HC-7 to HC-10;
   - the `X-Forwarded-For` shape: a fixed chain, its length and the client's position;
   - IPv6;
   - whether a stop-first order exists (it doesn't: see §0);
   - the wake behavior;
   - the request timeout while waking.
   - **Stop point if HC-5 or HC-3 fails.**
2. **T2: verify Neon** (OQ-3), on a scratch Neon project or branch:
   - PostgreSQL 15, the direct endpoint, `verify-full` with the bundle path, channel binding;
   - UTC;
   - session advisory lock plus the heartbeat query, and 003d's startup `options` through Neon's proxy;
   - the lock release time after a hard kill.
   - **Stop point if the release is longer than the lock wait.**
3. T3: `deploy_rules` (tests first).
4. T4: `render_deploy` (tests first).
5. T5: `live_checks` (tests first).
6. T6: `deploy.yml` and `render.yaml`, plus GitHub environment setup. Before it: 003d amendment 1 (spec 003d tasks T11 to T13), because deploys depend on the waiting responder.
7. T7: docs (deployment, architecture, constitution, README section without the link, `.env.example`, SPEC.md).
8. T8: PR, CI, merge, first deploy and go-live checks 1 to 9.
9. T9: disruptive check, credential search, RNF-1 recheck, the second README PR, `validation.md`.

## 8. Approvals needed (AGENTS.md ask-first)

1. **New deploy configuration:** `.github/workflows/deploy.yml` and `render.yaml`.
2. **Publishing a public container image** on GitHub Container Registry (`ghcr.io/<owner>/service-monitoring-api`). It contains only the repository's code, as the public repository does.
3. **External accounts the owner creates:** Render (free, HC-10 checked at signup) and Neon (free). The owner also confirms the **region**: us-east-1 and `virginia` (D6).
4. **Credentials the owner creates and stores:** the Neon password, set in Render's dashboard, and the Render API key, stored in the GitHub environment `demo`. I never see or handle their values.
5. **Production actions on the live demo:**
   - the first deploy;
   - the rollback check;
   - the disruptive invalid-setting check, which also needs your OK at the time;
   - the 30-minute and wake measurements.
6. **The constitution edit** (principle 5 exception, already approved in the spec; applied in T7).

No new dependency and no schema or migration change.

## 9. RF coverage

| RF / RNF | Covered by |
|---|---|
| RF-1, RF-2 | Render HTTPS subdomain (T1), go-live step 4 |
| RF-3 | `render.yaml` (`numInstances: 1`, `WEB_CONCURRENCY=1`), 003d start command, T1 |
| RF-4 | `render.yaml` (only hops and seeds set), go-live step 3 |
| RF-5 | `live_checks seeds`, go-live steps 1 and 3 |
| RF-6 | T1 header shape, go-live step 6 |
| RF-7, RF-8, RF-9, RF-10 | D6, D7, T2, go-live steps 1 and 7; migrations through the start command |
| RF-11 | secrets only in Render and the GitHub environment, go-live step 11 |
| RF-12 | `render.yaml`, D8, `docs/deployment.md` |
| RF-13, RF-14 | `deploy.yml` gate, `deploy_rules`, workflow checks (§6) |
| RF-15 | D3 start-first handover (003d RF-5a), T1, go-live deploys |
| RF-16 | `render_deploy` failure exit, `rollback_allowed`, go-live steps 9 and 10 |
| RF-17, RF-18 | `healthCheckPath`, Render's 15-minute deploy window (well above 180 s), T1 |
| RF-19 | go-live step 10 (exit status 1, restart with backoff) |
| RF-20, RF-21 | §0 start-up measurements, go-live step 8 |
| RF-22, RF-23 | README section in T7, link and figures in the second PR (T9) |
| RF-24 | `docs/deployment.md` |
| RNF-1 | §5, rechecked in T9 |
| RNF-2, RNF-3 | `live_checks latency` and `wake`, go-live steps 5 and 8 |
| RNF-4 | no app change, OpenAPI snapshot, CI |
| RNF-5 | `live_checks smoke` after every deploy |
| RNF-6 | §0 (63 to 83 MB at 0.1 CPU), rechecked live in T9 |

## 10. Risks and stop points

- **The handover takes longer than the lock wait** (Render stops the old instance late). The new start fails, Render restarts it, and the old one keeps serving. If this repeats, the owner raises `DEMO_LOCK_WAIT_SECONDS` (a spec 004 RF-4 amendment, since it is a demo tunable). The first real deploys in T8 measure the handover time.
- **Render's proxy chain changes length after go-live.** Measured in T1 as 3 entries (spec amendment 1). A shorter chain makes the counted entry forgeable, and a longer one gives every visitor one shared address. The re-check rule in RF-24 covers it, and `docs/deployment.md` describes the probe.
- **Neon keeps a dead session's lock longer than the 60 s lock wait** through its proxy. T2 stops. Options are raising `DEMO_LOCK_WAIT_SECONDS` (still a default change, so it needs a spec amendment) or accepting a slower restart.
- **Wake time:** the measured start-up is about 24 s on 0.1 CPU with a warm local database. Render's container start and Neon's cold start add to that, and T1 and step 8 measure the total against RF-20's 60 s.
- **The Neon free plan changes** (limits or versions): recorded in `docs/deployment.md`, and the spec is amended if RF-7 is affected.
