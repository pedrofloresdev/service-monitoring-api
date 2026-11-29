# Tasks - 004 Public demo deployment

Spec: [spec.md](spec.md). Plan: [plan.md](plan.md). One task at a time, each committed with `Refs: specs/004-demo-deploy Tn`. Run the quality checks before each commit: `ruff check .`, `ruff format --check .`, `mypy`, `pytest`.

**Owner** marks a step only the owner can do: creating accounts, handling credential values, or giving the OK for an action on the live demo. I never see or handle credential values.

- [x] **T1. Verify Render against the host criteria (stop point).** HC-1 to HC-10, RF-1 to RF-3, RF-6, RF-15, RF-17, RF-20
  - **Owner:**
    - create the Render account (free, region `virginia`) and record whether signup asked for a card and what Render says about billing (HC-10);
    - create a throwaway image-backed free web service from a public header-echo image;
    - create an API key and keep it in a local environment variable for the probe run.
  - Probe, in order:
    1. HTTPS on the free subdomain with `curl` and no `-k`; plain HTTP is redirected or refused.
    2. The `X-Forwarded-For` the app receives: a fixed chain, its length and the client's position, from two networks, with a forged header and with two header lines (spec amendment 1: 3 on Render).
    3. The connection address the app sees, and any second hostname (HC-4).
    4. IPv6 reachability.
    5. The `PORT` value, and whether `WEB_CONCURRENCY` is set by default.
    6. Suspend, set image, resume, timed with an image that logs its start and stop times, so the old instance is shown stopped before the new one starts (HC-5). If needed, the alternative order: suspend, resume plus deploy.
    7. Spin-down after 15 minutes idle, and the wake as a fresh process start; Render holds the first request, or returns its own response, until the app is up; the request timeout during the wake.
    8. Restart events visible after a process exit (HC-7), and a manual redeploy of an earlier image from the history (HC-8).
  - Record the results at the top of `plan.md` §0 (the "Desk research" items become "verified").
  - **Result (2026-11-29):** done. HC-3 passed with a 3-proxy chain, so spec amendment 1 set hops = 3. HC-5 failed: no stop-first order exists. That led to spec amendment 2 and 003d amendment 1 (waiting responder). Details are in plan §0.
  - **Owner:** delete the throwaway service.
  - Done when: every HC has a recorded PASS or FAIL with the observation behind it. If HC-3 or HC-5 fails, the plan stops and goes back to the owner with the options from plan §10. Otherwise `plan.md` names the confirmed suspend, image, resume order.

- [x] **T2. Verify Neon (stop point).** OQ-3, RF-7 to RF-10, RNF-1
  - **Owner:**
    - create the Neon account and a **scratch** project (aws-us-east-1, PostgreSQL 15);
    - put its direct connection string, with `sslmode=verify-full&sslrootcert=/etc/ssl/certs/ca-certificates.crt&channel_binding=require`, in a local environment variable.
  - Probe from the project image (container), using a throwaway script in the scratchpad, never committed:
    - `SELECT version()` (15.x); `SHOW timezone` (UTC);
    - the connection succeeds with `verify-full`, fails with a wrong `sslrootcert`, and is refused with `sslmode=disable`;
    - the pooled hostname is not used;
    - `pg_try_advisory_lock` and 003d's heartbeat query succeed;
    - 003d's lock connection options (keepalive and startup `options`) are accepted through Neon's proxy;
    - `python -m app.serve` with demo mode on against the scratch project reaches `/health` 200, and the logs show the lock acquired and the migrations applied;
    - **hard kill** of a process holding the lock (`docker kill -s KILL`), then the time until a new process acquires it, 3 runs;
    - Neon's free limits as shown in the console.
  - Record the results in `plan.md` §0.
  - **Owner:** delete the scratch project.
  - **Result (2026-11-29):** done. Every check passed except one: a silently dropped holder kept the lock for more than 21 minutes. That led to 003d amendment 1, RF-6a, with `idle_session_timeout` measured at 26 s. The scratch project is kept until the 003d tasks are tested against it, then deleted.
  - Done when: each item has a recorded result. If the lock release takes longer than 60 s (the lock wait), the plan stops and goes back to the owner (plan §10).

- [x] **T3. Pure deploy rules, tests first.** RF-13, RF-14, RF-16
  - `tests/test_deploy_rules.py` (red), then `tools/deploy_rules.py` with:
    - `gate`;
    - `passing_commit`;
    - `migration_files`;
    - `rollback_allowed`;
    - `classify_deploy` (plan §3.2).
  - Done when: tests cover every gate reason (not a push, not `master`, fork, CI failed, superseded, ok), a green re-run counting as passing, the rollback rule with added, removed and equal migration files, and unknown deploy statuses as pending. All quality checks are green, with coverage at or above the floor.

- [x] **T4. Render deploy CLI, tests first.** RF-13 to RF-17
  - `tests/test_render_deploy.py` (red, `httpx.MockTransport`), then `tools/render_deploy.py`:
    - `deploy <sha>` triggers one deploy of the commit's image (`POST /deploys` with `imageUrl`; start-first handover, plan D3), then polls, with timeouts from `DEPLOY_*` environment variables and their defaults;
    - `status` prints the live image.
  - Done when tests show all of the following, and all quality checks are green:
    - the exact call order;
    - each timeout failing with its stage name and exit status 1;
    - a failed deploy status exiting 1;
    - `/health` polled until 200 within the 10-minute limit;
    - the API key never appearing in output or exceptions (asserted on captured output);
    - API error responses reported without their headers.

- [x] **T5. Live check CLI, tests first.** RF-5, RF-6, RF-20, RNF-2, RNF-3, RNF-5
  - `tests/test_live_checks.py` (red), then `tools/live_checks.py` with:
    - `smoke`;
    - `latency`;
    - `wake`;
    - `ratelimit` (with an optional forged `X-Forwarded-For`);
    - `seeds` (plan §2).
  - Done when tests cover all of the following, all quality checks are green, and `python -m tools.live_checks seeds` against the plan §0 candidates gives the same results recorded there:
    - the p95 of 20 samples;
    - the wake timer with a fake clock;
    - the rate-limit loop stopping at the first 429 and printing `Retry-After`;
    - seed checks rejecting a redirect, a wrong status, and `robots.txt` disallowing `/` for `*` or for the check user agent, while ignoring rules for other agents;
    - `smoke` failing when the status list lacks a seed or `GET /` lacks the demo notice.

- [ ] **T6. Deploy workflow and Blueprint.** RF-3, RF-4, RF-11 to RF-15, RF-17
  - Add `.github/workflows/deploy.yml` (plan §3.1: gate, build, release; actions pinned by SHA; per-job permissions; concurrency `deploy-demo`) and `render.yaml` (plan §2 and §4, with the seed list confirmed by the owner, OQ-2).
  - **Owner:**
    - confirm the seed list;
    - create the GitHub environment `demo`, limited to `master`, with the secret `RENDER_API_KEY` and the variables `RENDER_SERVICE_ID` and `DEMO_BASE_URL`;
    - create the real Neon project (aws-us-east-1, PostgreSQL 15, compute fixed at 0.25 CU);
    - create the Render service from the Blueprint, entering `DATABASE_URL` in the dashboard, then turn Blueprint auto-sync off and the service's auto-deploy off. The service stays suspended until T8.
  - Requires: spec 003d tasks T11 to T13 (waiting responder and idle session timeout) merged first, or in the same PR.
  - Done when:
    - the seed list passes `python -m tools.live_checks seeds` (RF-5, part 1);
    - `actionlint` (run in a throwaway container, not added as a dependency) reports no errors for `deploy.yml`;
    - `render.yaml` sets only the four demo variables from plan §4, with `DEMO_TRUSTED_PROXY_HOPS` equal to the chain measured in T1 (3);
    - a PR run on this branch shows the deploy gate skipped with the reason "not a push", with no build or release job and no secret read;
    - the owner's setup steps are confirmed done.

- [ ] **T7. Documentation and constitution.** RF-12, RF-18, RF-22, RF-24, exception
  - Add `docs/deployment.md` (every RF-24 item; dashboard-only settings with values; secret names only; the manual Blueprint sync after a merge that changes `render.yaml`; manual deploy and rollback runs; the grace and lock-setting rule from RF-18; the measured proxy chain (3) and how to re-check it).
  - Add `docs/architecture.md` §12 (pipeline and the start-first handover through 003d's waiting responder, with the trade-offs moved to §13).
  - Add the README "Live demo" section without the link yet (RF-22 items, with placeholders for the URL and wake figure).
  - Add the principle 5 exception to `docs/constitution.md`.
  - Update the `.env.example` URL example, with placeholders only, and the `docs/SPEC.md` scope line.
  - Done when:
    - every RF-22 and RF-24 item maps to a heading or paragraph, checked against the spec list in the commit message;
    - a search of the diff for `neon.tech` hostnames, `onrender.com` service names or key-like strings finds only placeholders;
    - all quality checks are green.

- [ ] **T8. Merge, first deploy and go-live checks 1 to 9.** RF-1 to RF-10, RF-13 to RF-17, RF-20, RF-21, RNF-2, RNF-3, RNF-5
  - **Owner:** OK to push and open the PR.
  - I push, open the PR and get CI green. **Owner:** merge.
  - The automatic deploy of the merge commit runs, or, if the service needs its first image, the owner runs `deploy.yml` manually for the `master` head (RF-14).
  - Run plan §3.3 steps 1 to 9 with `tools/live_checks`, recording each command and its output in `validation.md`. Step 8's reset wake needs a day boundary, and step 9 is the rollback with the owner's OK.
  - Done when every completion criterion except the disruptive check, the credential search and the README link has a recorded PASS, or a FAIL raised with the owner. That covers the first deploy, transport, seeds, latency, client identification from two networks (plus IPv6 if served), 30 minutes without a restart, three normal wakes plus one with a reset, and the rollback and redeploy. Wake times within 60 s, and within 120 s with a reset.

- [ ] **T9. Disruptive check, credential search, publication.** RF-11, RF-16, RF-19, RF-22, RF-23, RNF-1, RNF-6
  - **Owner:** OK at the time, then plan §3.3 step 10: the invalid `DEMO_RATE_GENERAL_LIMIT` set in the dashboard, which redeploys. Record the new instance's exit status 1, its restarts with backoff, the failed deploy, the old instance still serving, and the recovery once the setting is restored.
  - Step 11: the credential search over the repository history, README, downloaded Actions logs and Render logs. **Owner** supplies the values to search for, on their own machine.
  - Recheck RNF-1 use (Render hours, Neon CU-hours and storage) and RNF-6 memory in Render's metrics.
  - Then the second, docs-only PR: the README link plus the measured figures, with CI green, the owner's merge and `smoke` after its deploy (RF-23).
  - Fill in `validation.md`, set the spec to implemented if every item passes, and update MEMORY.md.
  - Done when every completion criterion and RNF has PASS evidence (commands, outputs, run IDs, dates and the owner's OK for the disruptive check), and the README link is live.

## RF coverage

| Req | Tasks |
|---|---|
| RF-1, RF-2 | T1, T8 |
| RF-3, RF-4 | T1, T6, T8 |
| RF-5 | T5, T6, T8 |
| RF-6 | T1, T5, T8 |
| RF-7 to RF-10 | T2, T6, T8 |
| RF-11 | T6, T7, T9 |
| RF-12 | T6, T7 |
| RF-13, RF-14 | T3, T4, T6, T8 |
| RF-15 | T1, T4, T6, T8 |
| RF-16 | T3, T4, T8, T9 |
| RF-17, RF-18 | T1, T4, T6, T7 |
| RF-19 | T1, T9 |
| RF-20, RF-21 | T1, T5, T8 |
| RF-22, RF-23 | T7, T9 |
| RF-24 | T7 |
| RNF-1 | T2, T9 |
| RNF-2, RNF-3, RNF-5 | T5, T8 |
| RNF-4 | every task (no app change, CI green) |
| RNF-6 | T9 (local measurement in plan §0) |
