# 006 - `GET /` for browsers: tasks

Status: approved (2026-12-07)
Spec: `spec.md` (approved 2026-12-07, change 1) · Plan: `plan.md` (approved 2026-12-07)

Rules for every task:
- Implement one task, then stop.
- Logic is written test first (red, then green).
- After each task, run `ruff check --fix`, then `ruff check .`, `ruff format --check .`, `mypy` and `pytest` (coverage ≥ 88), chained with `set -o pipefail`.
- Commit each task with `Refs: specs/006-root-redirect Tn`.

## Tasks

- [x] **T1. The pure rule, test first.** Write `tests/test_negotiation.py` first, then `app/services/negotiation.py`: `parse_accept`, `quality`, `prefers_html` (plan §2). RF-1, RF-2, RF-4, RNF-2
  - Done when the tests failed first and pass after, covering:
    - every row of the spec's example table;
    - an empty list, an empty string, and only spaces or commas;
    - case, extra parameters and `q=0`;
    - `text/*` and `application/*` specificity, duplicates of the same specificity, and two header values;
    - malformed parts dropped while valid ones still count (`q=abc`, `q=1.5`, `;;;`, `html`, `*/html`);
    - `image/png` only.

    All quality checks are green.

- [x] **T2. The route.** Change `root()` in `app/main.py` (plan §3): inject `Request` and `Response`, add the `DOCS_PATH` constant, redirect when `prefers_html(request.headers.getlist("accept"))`, and set `Vary: Accept` on both paths. Tests first in `tests/test_root.py` (the demo-mode tests live there too; the existing notice tests in `tests/test_demo_startup.py` now call `root_info()`, the JSON part, with unchanged assertions). RF-1, RF-2, RF-3, RF-5, RNF-1
  - Done when the tests failed first and pass after, showing:
    - **redirect:** `307`, `Location: /docs`, `Vary: Accept` and an empty body for a browser header and for `text/html`, and `/?x=1` redirecting to `/docs`;
    - **JSON:** the same three keys and `Vary: Accept` for no header, `*/*`, `application/json`, a tie, a lower HTML quality, `image/png` and a malformed header;
    - **other methods:** `HEAD /` and `POST /` answer 405 with `Allow: GET`;
    - `app.docs_url == DOCS_PATH`;
    - **demo mode:** a browser is redirected, and `*/*` gets `demo_notice` and `next_reset_at`.

    The OpenAPI snapshot test and every existing test pass unchanged, and all quality checks are green.

- [ ] **T3. Documentation.** Update `README.md` (where `GET /` is described), `docs/architecture.md` (§1 component line and next to the `GET /` notice in §9) and the `GET /` line in `AGENTS.md`. RF-6
  - Done when:
    - each document says that a browser (an `Accept` that prefers HTML) is redirected to `/docs` with a 307, and that other clients get the JSON;
    - the documents mention `Vary: Accept`, and that `HEAD /` still answers 405;
    - all quality checks are green.

- [ ] **T4. PR, deploy check and validation.**
  - **Owner:** OK to push and open the PR.
  - Get CI green. **Owner:** merge.
  - After the automatic deploy, run the plan §5 checks against the demo.
  - Write `validation.md`, set the spec to implemented, and update MEMORY.md.

  Criteria 4, 6
  - Done when:
    - CI is green on the PR, with all five checks;
    - after the deploy, `curl -sI` with a browser `Accept` shows `307` and `location: /docs`;
    - a plain `curl` shows the JSON, and `live_checks smoke` gives OK;
    - every completion criterion has evidence in `validation.md`.

## RF coverage

| RF / RNF | Tasks |
|---|---|
| RF-1, RF-2 | T1, T2 |
| RF-3, RF-5 | T2 |
| RF-4 | T1 |
| RF-6 | T3 |
| RNF-1 | T2, T4 |
| RNF-2 | T1 |
| RNF-3 | no task adds a dependency or a migration |
