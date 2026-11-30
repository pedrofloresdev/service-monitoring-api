# Public demo deployment (maintainers)

How the public demo runs, how it is set up, deployed, rolled back and checked. Spec: `specs/004-demo-deploy/spec.md`. Measured facts behind each choice: `specs/004-demo-deploy/plan.md` §0.

**Credentials are named here, never written down.** Their values live only in Render's dashboard and in the GitHub environment `demo`.

## 1. What runs where

| Piece | Where | Notes |
|---|---|---|
| API | Render free web service `service-monitoring-api-demo`, region Virginia, image-backed | 0.15 CPU, 512 MB (as Render's dashboard shows; no memory or CPU graphs on the free plan); sleeps after 15 minutes without requests and wakes on the next one |
| Image | `ghcr.io/pedrofloresdev/service-monitoring-api:<sha>` (public), plus `:latest` | built by `.github/workflows/deploy.yml` for each deployed commit |
| Database | Neon free, project for the demo, AWS us-east-1, PostgreSQL 15, direct endpoint | scale-to-zero after 5 minutes idle; 100 CU-hours and 1 GB per month |
| Deploy trigger | `.github/workflows/deploy.yml` | after CI passes on `master`, or run by hand |
| Non-secret settings | `render.yaml` | Blueprint auto-sync off (section 5). Seeds set `check_interval: 300`, one request every 5 minutes per site. |

## 2. One-time Neon setup (constitution principle 5 exception, spec 004)

Done once in Neon's console. Record any later change here.

| Setting | Value |
|---|---|
| Plan | Free |
| Project | dedicated to the demo, empty before the first deploy |
| Region | AWS us-east-1 (N. Virginia) |
| PostgreSQL version | 15 |
| Compute size | fixed at 0.25 CU (minimum and maximum), so 100 CU-hours last about 400 awake hours |
| Scale to zero | 5 minutes (the free plan's fixed value) |
| Role and database | the defaults Neon creates (`neondb_owner`, `neondb`) |
| Connection | the **direct** endpoint, not the pooled one (no `-pooler` in the host). The demo lock is a session lock (spec 003d). |

The connection string goes into Render as `DATABASE_URL`, with these query parameters instead of the ones Neon shows:

```
?sslmode=verify-full&sslrootcert=/etc/ssl/certs/ca-certificates.crt&channel_binding=require
```

`sslrootcert=system` does **not** work: the PostgreSQL client bundled with `psycopg2-binary` looks for CA certificates in its own build path. The image's CA bundle file is named explicitly instead. The parameter names aren't secret; the whole string is.

Allowed console operations after setup: changing the password (section 8), restoring an archived project, read-only inspection, and recreating the database before go-live only. The schema changes only through migrations, and data only through the API.

## 3. One-time Render setup

1. Create the service from the Blueprint (`render.yaml`) after the first image exists (section 4, "First deploy"). Enter `DATABASE_URL` when asked (`sync: false`).
2. Dashboard-only settings, recorded here:

   | Setting | Value |
   |---|---|
   | Blueprint auto-sync | off |
   | Service auto-deploy | off (deploys come only from the workflow) |
   | Health check grace | Render waits up to 15 minutes for a new instance to pass `/health` during a deploy. That is far above the 180 s start-up bound (spec 004 RF-18). If `DEMO_LOCK_WAIT_SECONDS` or `DEMO_LOCK_TIMEOUT_SECONDS` are raised, check that the bound still fits. |
   | Health check path | `/health` (from `render.yaml`) |

3. GitHub, Settings → Environments → `demo`:
   - **Deployment branches:** `master` only;
   - **secret:** `RENDER_API_KEY` (Render → Account settings → API keys);
   - **variables:** `RENDER_SERVICE_ID` (`srv-…`, from the service URL) and `DEMO_BASE_URL` (`https://<service>.onrender.com`).

## 4. Deploys

**Automatic:** every push to `master` runs CI. When CI finishes, `deploy.yml` runs three jobs:
- `gate` deploys only if the run was a push to `master` in this repository, CI succeeded, and the commit is still the `master` head;
- `build` pushes the image;
- `release` calls Render's API once and waits up to 10 minutes for "live" and `/health` 200.

A late green re-run of an older commit is skipped ("superseded"), so the demo is never downgraded. Docs-only merges deploy too.

**How Render switches versions (start-first):**
1. Render starts the new instance. While the old one holds the demo lock, the new one answers `/health` 200 and everything else 503 with `Retry-After` (spec 003d RF-5a).
2. Render stops the old instance, which releases the lock as it stops.
3. The new one takes the lock, migrates and serves.

If the new version can't start, Render keeps the old one and cancels the deploy after 15 minutes. The `release` job fails with the stage name.

**Manual:** Actions → "Deploy demo" → Run workflow, with the full SHA of a passing `master` commit and `mode: deploy`. Only the repository owner can run it, and only for a commit whose push to `master` passed CI.

**First deploy:**
1. Merge the PR. `deploy.yml` builds and pushes the image, and `release` fails because the service doesn't exist yet. That's expected.
2. Create the Render service from the Blueprint (section 3) and set the environment variables.
3. Run "Deploy demo" by hand for the `master` head.

**After every deploy:** run the check (section 6).

## 5. Changing `render.yaml`

Auto-sync is off, so a merged change doesn't reach Render by itself. After the merge has passed CI, open Render → Blueprints → the demo Blueprint → **Manual sync**. The sync redeploys start-first, like any deploy. Then run the check (section 6).

The sync always also proposes changing the image from the live `:<sha>` to `:latest`, because workflow deploys pin the exact commit. That is safe only when `:latest` is the live image, which is true after a successful "Deploy demo" run (the `build` job pushes `:latest`). It is **not** true after a run that failed after `build`: `:latest` then points to the failed image. If in doubt, compare digests:

```bash
R=pedrofloresdev/service-monitoring-api
TOKEN=$(curl -s "https://ghcr.io/token?scope=repository:$R:pull" | python3 -c "import json,sys;print(json.load(sys.stdin)['token'])")
for tag in latest <live-sha>; do curl -sI -H "Authorization: Bearer $TOKEN" \
  -H "Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json" \
  "https://ghcr.io/v2/$R/manifests/$tag" | grep -i docker-content-digest; done
```

## 6. Check after a deploy (spec 004 RNF-5)

```bash
DEMO_BASE_URL=https://<service>.onrender.com \
DEMO_SEED_SERVICES='<the list from render.yaml>' \
python -m tools.live_checks smoke
```

It checks that `/health` is 200, that `/api/v1/status` lists every seeded service, and that `GET /` has `demo_notice`. If it fails, roll back (section 7). The other checks (`latency`, `wake`, `ratelimit`, `seeds`) are described in `python -m tools.live_checks --help`.

## 7. Rollback (spec 004 RF-16)

Roll back to the **last healthy commit** (the last one that answered `/health` with 200 on the demo). This is allowed only if the failing commit adds no migration file compared with it, because the new schema may already be applied. Check from git:

```bash
diff <(git ls-tree --name-only <failing-sha> migrations/versions/) \
     <(git ls-tree --name-only <target-sha>  migrations/versions/)
# any line starting with "<" = a migration the target lacks -> don't roll back; fix forward
```

To roll back, run "Deploy demo" with the target SHA and `mode: rollback`. The workflow runs the same check against the current `master` head and refuses if it fails. Otherwise, fix forward with a PR.

## 8. Replacing a leaked credential

- **Neon password:**
  1. In Neon's console, reset the role's password (an allowed console operation).
  2. Update `DATABASE_URL` in Render's dashboard, keeping the query parameters from section 2. This redeploys.
  3. Run the check (section 6).

  Between the first and second steps the demo can't connect: the lock heartbeat fails, the process restarts and keeps failing until the new secret is deployed. That short outage is accepted.
- **Render API key:** revoke it in Render, create a new one, and update the `demo` environment secret in GitHub.

## 9. Pausing the demo

Render → the service → Settings → bottom of the page → **Suspend Web Service**. Resume the same way. Use it, for example, if a seeded site starts forbidding automated requests. A seed removed from the list stays in the database as a protected service, because there is no safe way to retire it while demo mode is on (a known gap, recorded in the spec). Pausing is the stop-gap.

## 10. Client identification (spec 004 amendment 1)

On Render, the app receives `X-Forwarded-For` with three appended entries: `client, Cloudflare edge, Render internal proxy`. That is why `DEMO_TRUSTED_PROXY_HOPS` is 3. If the chain gets shorter, a client could forge the entry counted as its address. If it gets longer, every visitor would share one address and one budget.

**Re-check** after a change of host, or any change Render announces to its proxy or domains. Not after ordinary deploys.
1. Create a throwaway free web service from the image `mendhak/http-https-echo:38`, with `HTTP_PORT=10000`.
2. Request it from two networks (for example home and mobile data), plain and with a forged `X-Forwarded-For: 198.51.100.9`.
3. The client's address must be the third entry from the right every time.
4. Delete the throwaway service.

Repeat the disruptive go-live check (spec 004 completion criteria: a deploy made to fail with an invalid setting) after the same kinds of change.

## 11. Limits and costs

Free tiers only, with no backups and no monitoring. Neon stays awake while the API is awake, because the lock heartbeat queries every 10 s. So Neon's 100 CU-hours (about 400 awake hours at 0.25 CU) are the tightest limit. Stored checks grow by at most about 0.3 MB a day while awake (spec 004 plan §5). When a limit is reached, or Neon archives an inactive project, the demo is unavailable until the limit resets or the project is restored.
