# Validation - 004 Public demo deployment

**Verdict: IN PROGRESS** (go-live checks 1 to 11 pass; pending: only Neon's usage reading for RNF-1).

Live demo: `https://service-monitoring-api-demo.onrender.com` (Render free, Virginia; Neon free, aws-us-east-1, PostgreSQL 15). Implementation PR #12, merged as `2e00781`. CI run 46219993917 on the PR was green (all five checks).

## Pre-merge verification (T1 to T7)

T1 (Render) and T2 (Neon) results are in `plan.md` §0. They led to spec amendments 1 (hops = 3) and 2 (start-first handover), and to spec 003d amendment 1 (waiting responder, `idle_session_timeout`). Local checks before the PR:
- `ruff`, `format` and `mypy` clean;
- `pytest`: 1078 passed;
- `pytest -m postgres`: 44 passed;
- `schema_check`: no differences;
- actionlint with shellcheck: clean.

## Deploys

| Item | Result | Evidence |
|---|---|---|
| First automatic run after the merge | PASS (expected partial) | `deploy.yml` run 46300329465. `gate` passed. `build` first failed with `denied` (the package had no Actions write access); after the owner granted it, a re-run of the failed jobs passed. `release` failed as expected: `missing environment variable(s): RENDER_API_KEY, RENDER_SERVICE_ID, DEMO_BASE_URL` (the Render service didn't exist yet). The image is public: anonymous manifest requests return 200 for `:latest` and `:2e00781…`. |
| First start on Render (from the Blueprint) | PASS after a fix | The first attempt used the pooled Neon host (`-pooler`). The demo refused to start with Neon's `unsupported startup parameter in options: tcp_keepalives_idle`, as intended (spec 003d needs a real session). With the direct host it started. |
| Manual deploy through the workflow (RF-14, RF-15) | PASS | `deploy.yml` run 46302349080 (`workflow_dispatch`, `2e00781`): gate `deploy=true reason=ok`, build, then release `deploy dep-dc680jk9v7es73d0lfb0 … live after 23 s`, `/health 200 after 34 s`. |
| Automatic deploy after a merge (RF-13) | PASS | PR #13 merged as `b62d9ea`. CI run 46314309119 passed on `master`, then `deploy.yml` run 46314486695 (`workflow_run`) gave `reason=ok`, build, release `live after 24 s`, `/health 200 after 24 s`. |
| Pull requests never deploy (RF-14) | PASS | `deploy.yml` runs are only `workflow_run` for `master` pushes (46300329465, 46314486695) and `workflow_dispatch` (46302349080, 46314671792, 46314826066). PR #13's CI run on `24ed7ac` produced no deploy run (the `branches: [master]` filter). |
| Start-first handover seen by a client polling every second | PASS, with a wording correction | 62 s all 200, then 4 s of `/health` 200 with `/api/v1/status` 503 (the waiting responder), then about 4 s of 502 on everything (the app's start-up before uvicorn binds the port), then all 200. 003d RF-5a's "well under one second" was corrected to the measured app start-up (owner-approved, `5cda826`). |

## Go-live checks (plan §3.3)

| Step | Result | Evidence |
|---|---|---|
| 1. Seeds before the first deploy | PASS | `python -m tools.live_checks seeds`: Example, Python, IANA, PostgreSQL and FastAPI OK (Wikipedia excluded: 403 to the check user agent) |
| 1. Neon setup | PASS | T2 on the scratch project: PostgreSQL 15.20, timezone GMT, direct endpoint, `verify-full` connects, wrong CA, `sslrootcert=system` and `sslmode=disable` refused. The live project uses the same settings (`docs/deployment.md` §2). |
| 2. First deploy | PASS | above |
| 3. Smoke and seeds' first checks | PASS | `live_checks smoke`: OK. The first 3 stored checks of seeds 1 to 5 are all UP. |
| 4. Transport | PASS | HTTPS 200 with `ssl_verify_result=0` (`curl`, no `-k`). Plain HTTP: 301 to HTTPS. HC-4: the hostname resolves only to Cloudflare addresses (T1). |
| 5. Latency (RNF-2) | PASS | `live_checks latency`: p95 155 ms over 20 requests (min 99, max 161) |
| 6. Client identification (RF-6) | PASS | Network A: 60 accepted, then 429 with `Retry-After: 53`; with a forged `X-Forwarded-For: 198.51.100.9`, still 429. Network A was then kept limited for 3 minutes (180 accepted, exactly 60 per minute, and 122 rejected with 429), and meanwhile network B (mobile data) got 200 with all 5 services. IPv6: not served by Render (no AAAA record), so IPv4 only is verified. |
| 7. 30 minutes without a restart (RF-9) | PASS | `live_checks smoke` every 2 minutes from 19:47 to 20:19 UTC: 14 of 16 OK. The 2 failures (19:47, 20:01) were 429s from the intentional rate-limit tests on the same network. They showed `smoke` misreporting a 429 as missing services, fixed in `ea95d14`. No restart: every start runs an immediate first check of each seed, so a restart shows as a check off the 60 s rhythm. Seed 1's stored checks (`/api/v1/metrics/services/1`) run every 60 s without a break from 19:43:32 (the deploy) to 20:31:32. |
| 8. Wake (RF-20, RF-21, RNF-3) | PASS | After 17 minutes with no requests, `live_checks wake` (first request until `/health` 200): **17.3 s** (20:36 UTC), **12.3 s** (20:55), **17.4 s** (21:13). All under the 60 s target. The demo stayed 200 for the next minute. Each wake was a fresh process start: seed 1's checks stop while it sleeps (gaps 20:31:32 to 20:37:11, 20:53:11 to 20:56:17, 21:10:17 to 21:13:36) and restart with an off-rhythm first check at the wake time. Render spun the instance down 12 to 14 minutes after the last request. README figure: up to about 20 s. **Wake with a due reset:** a visitor service ("Visitor probe (004 reset check)", id 6) was created at 23:30:17 UTC on 2026-11-29, with `GET /` showing `next_reset_at` 2026-11-30T00:00:00Z. No requests until 00:05:00 UTC on 2026-11-30, then `live_checks wake`: **17.3 s**, under the 120 s target. Afterwards `next_reset_at` was 2026-12-01T00:00:00Z and `/api/v1/status` listed only the five seeds (the visitor service was removed by the reset). |
| 9. Rollback (RF-16) | PASS | `deploy.yml` run 46314671792, `mode: rollback` to the previous healthy commit `2e00781`: gate `reason=ok`, `rollback allowed` (no migration file added by `b62d9ea`), `live after 24 s`, `/health 200 after 34 s`, `smoke: OK`. Then run 46314826066 redeployed the head `b62d9ea`: `live after 24 s`, `smoke: OK`. |
| 10. Disruptive check (RF-16, RF-19) | PASS | The owner delegated it, then ran it in Render's dashboard on 2026-11-29: `DEMO_RATE_GENERAL_LIMIT=abc` (22:18 UTC). Render: `Deploy failed for dc3f08d, Exited with status 1`; log `Invalid demo settings: DEMO_RATE_GENERAL_LIMIT: must be a whole number written with decimal digits only`. A monitor polling every 2 s from 22:18:44 saw `/health` 200 on every sample and the API 200: the old instance kept serving throughout, and no deploy failure reaches visitors. Variable deleted at 22:22 UTC: `Deploy live for dc3f08d`, with the usual handover (one 503 from the waiting responder, 4 s of 502), then `smoke: OK`. Automatic restart after an exit (RF-19): when the first Blueprint start failed (pooled URL), Render's log showed `Instance srv-… restarted` after the exit with status 1. |
| 11. Credential search (RF-11) | PASS | Pattern search, without needing the values: Neon passwords start with `npg_` and Render keys with `rnd_`. Also searched for `postgresql://user:password@ep-` URLs and `neon.tech` hosts. Zero hits in `git log -p --all`, in the working tree and in the downloaded logs of the last 15 Actions runs (`RENDER_API_KEY` shows as `***`). The Render logs the owner shared contain only the Neon hostname, never the password (spec 003d's messages remove it). |
| 12. README link (RF-23) | PASS | PR #14 merged as `87bb84e` on 2026-11-30. CI run 46343466141 green on `master`, then `deploy.yml` run 46343654126 (`workflow_run`): `reason=ok`, `live after 24 s`, `/health 200 after 24 s`. `live_checks smoke` at 02:55 UTC: OK. The README on `master` links `https://service-monitoring-api-demo.onrender.com`. |
| RNF-1 cost and use, Render (T9) | PASS | Owner's reading of Render's billing page on 2026-11-29 (Hobby workspace, no card on file): free instance hours 0.98 of 750, bandwidth 8 MB of 5 GB (the service page shows 9 MB outbound), pipeline minutes 0 of 500, 1 of 25 services, month to date $0.00, projected November $0.00. Render's hour count lags: the demo was awake longer that day (go-live checks from 19:43 UTC). Even always awake, a 30-day month is 720 h, under the 750 h limit. |
| RNF-1 use, Neon (T9) | PENDING | CU-hours and storage from Neon's usage page, taken by the owner. |
| RNF-6 memory and CPU (T9) | PASS by indirect evidence | Render's free plan doesn't show application metrics ("Upgrade to any paid compute plan to view application metrics"). Limits shown: 512 MB memory, 0.15 CPU. The local measurement under tighter limits (plan §0: 0.1 CPU, 512 MB) was 63 to 83 MB after start-up. Live, no out-of-memory restart happened: the 30-minute run (step 7) and the stored-check timeline show no unexpected restart, and the wakes and handovers met their targets. |
