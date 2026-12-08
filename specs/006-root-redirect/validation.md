# Validation - 006 `GET /` for browsers

**Verdict: PASS** (2026-12-07). Every completion criterion has evidence below.

PR #20, merged as `aeea936`.

| Task | Commit |
|---|---|
| T1, the rule | `e9c45e7` |
| T2, the route | `c08c527` |
| T3, the docs | `2dff290` |

## Local checks

| Check | Result |
|---|---|
| `ruff check .`, `ruff format --check .`, `mypy` | clean |
| `pytest` | 1243 passed, coverage 97.5% (floor 88) |
| OpenAPI snapshot test | passes, document unchanged |

## Completion criteria

| # | Criterion | Result | Evidence |
|---|---|---|---|
| 1 | Pure rule, tested first | PASS | `tests/test_negotiation.py`, 42 tests. It covers the spec's examples, an empty or odd header, case, extra parameters, `q=0`, specificity, duplicates and two header values. Malformed parts (`q=abc`, `q=1.5`, `q=-1`, `;;;`, `html`, `*/html`, `/`) are dropped while valid ones still count. RFC qvalue forms are accepted and others rejected. The tests failed at import before the module existed. |
| 2 | Redirect | PASS | `tests/test_root.py::test_a_browser_is_redirected_to_the_docs`: a browser header, `text/html` and `Text/HTML;charset=utf-8` each give `307`, `Location: /docs`, `Vary: Accept` and an empty body. `test_the_query_string_is_not_carried_over` and `test_two_accept_headers_are_read_together` also pass. `HEAD /` and `POST /` answer 405 with `Allow: GET` (`test_other_methods_answer_405_as_before`). |
| 3 | JSON | PASS | `test_everyone_else_gets_the_json`: no header, `*/*`, `application/json`, a tie, a lower HTML quality, `image/png` and a malformed header each give `200`, the same three keys and `Vary: Accept`. In demo mode (`TestDemoMode`) a browser is redirected and `*/*` gets `demo_notice` and `next_reset_at`. The existing notice tests in `tests/test_demo_startup.py` call `root_info()`, with assertions unchanged. |
| 4 | Schema and checks | PASS | OpenAPI snapshot unchanged. There's no migration and no new dependency. PR #20 CI: `lint`, `format`, `typecheck`, `test` and `migrations` all pass. On `master`: CI run 47969428619. |
| 5 | Docs | PASS | `README.md` (system table, explanation and `curl` examples; the demo notice line), `docs/architecture.md` (component table, and "Browsers on `GET /`" in §9), `AGENTS.md` (the `GET /` convention line, and no docstring on `root()`) |
| 6 | Live demo | PASS | After deploy run 47969686671 (2026-12-07):<br>- a `GET /` with a browser `Accept` gave `HTTP/2 307`, `location: /docs`, `vary: Accept`;<br>- following it with `Accept: text/html` ended at `/docs` with 200;<br>- a plain `curl /` gave `200`, `vary: Accept`, and the JSON with `demo_notice` and `next_reset_at`;<br>- `live_checks smoke` gave OK;<br>- `HEAD /` (`curl -I`) gave 405, as specified. |

## RNF

| RNF | Result | Evidence |
|---|---|---|
| RNF-1 | PASS | Every existing test passes. The only edit to an existing test changes the notice helper's call from `root()` to `root_info()`, with the same assertions. The snapshot is unchanged. |
| RNF-2 | PASS | Criterion 1 |
| RNF-3 | PASS | No dependency or migration |

## Notes

- The snapshot test caught a docstring on `root()`: FastAPI publishes it as the operation's description. It was replaced by a comment before the first commit of T2, and `AGENTS.md` records the rule.
- The spec named `tests/test_demo_startup.py` for the demo-mode test. The tests live in `tests/test_root.py`, next to the other route tests.

## `/sdd-validate` (2026-12-07)

The reviewer re-ran every check (`pytest` 1243 passed, snapshot unchanged) and probed the demo. Verdict: **SPEC FULFILLED**. The parser survived about 30 adversarial inputs (very long headers, unicode, NUL, off-grammar `q` values, uppercase `Q=`, spaces around `/`) without raising.

Non-blocking findings:
1. `docs/architecture.md` §12 still called PostgreSQL test parity "roadmap spec 006". It is 008 after the renumbering. **Fixed** in this PR.
2. Two `q` parameters in one range (`text/html;q=0.5;q=1`): the last wins. RFC 9110 leaves this open, and it never raises. **Accepted.**
3. A quoted parameter containing a comma (`charset="a,b"`) is split inside the quotes. The fragment is dropped as invalid, and the decision is unaffected. **Accepted.**
4. The demo-mode tests live in `tests/test_root.py`, not `tests/test_demo_startup.py` as the plan said. Coverage is equivalent, and this is already noted above. **Accepted.**

