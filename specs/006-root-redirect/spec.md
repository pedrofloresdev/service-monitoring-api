# Spec 006 - `GET /` for browsers

Status: implemented (2026-12-07; change 1 the same day: `HEAD /` stays as today; evidence in `validation.md`)

## Context and goal

`GET /` returns a small JSON document: `name`, `version` and `docs`, plus `demo_notice` and `next_reset_at` while demo mode is on (spec 003c). A person who opens the API's address in a browser, for example the public demo link in the README, sees raw JSON instead of something usable.

Goal: `GET /` serves both audiences:
- a browser, which prefers HTML, is sent to the interactive docs;
- every other client keeps the current JSON, unchanged.

Owner decisions (2026-12-07):
- **A redirect, not a page of our own.** The response is `307` to `/docs`.
- **Only `GET /` changes.** It still has no response schema (spec 000), and the API schema document stays identical.
- **`HEAD /` stays as today (change 1, 2026-12-07).** The plan measured that `HEAD /` already answers 405, because FastAPI doesn't add HEAD to GET routes. Only `GET /` changes.
- **A spec of its own**, not an amendment to spec 000, whose goal was no behaviour change. In the roadmap, this spec takes number 006, and alerting, PostgreSQL test parity and API auth move to 007, 008 and 009.

## Users

- **Visitors and reviewers** open the demo link in a browser and want to try the API.
- **Scripts, health tooling and API clients** call `GET /` and expect the JSON.

## User stories

- As a reviewer, I open the API's address in my browser and land on the interactive docs.
- As a script author, `curl` or my HTTP client still gets the same JSON from `GET /`.

## Definitions

- **Accept preference:** for a media type, the quality value of the most specific `Accept` range that matches it (RFC 9110):
  - for `text/html`: `text/html`, else `text/*`, else `*/*`;
  - for `application/json`: `application/json`, else `application/*`, else `*/*`.

  With no matching range, the quality is 0. A range without `q` has quality 1.
- **Prefers HTML:** the Accept preference for `text/html` is strictly greater than the one for `application/json`.

## Functional requirements

- **RF-1:** WHEN a client sends `GET /`, and its `Accept` header prefers HTML, THE SYSTEM SHALL answer `307 Temporary Redirect` with `Location: /docs` and no JSON body.
- **RF-2:** WHEN a client sends `GET /`, and its `Accept` header doesn't prefer HTML (including no header at all), THE SYSTEM SHALL return the current JSON document unchanged, including the demo-mode fields while demo mode is on.
- **RF-3:** THE SYSTEM SHALL include `Vary: Accept` on both responses of `GET /`, so that caches keep them apart.
- **RF-4:** IF the `Accept` header is malformed (an unparseable range, or a quality value that isn't a number from 0 to 1), THEN THE SYSTEM SHALL ignore the invalid ranges and decide with the rest. If nothing usable remains, it returns the JSON. It never answers 400 or 406.
- **RF-5:** THE SYSTEM SHALL keep the API schema document identical. `GET /` keeps no response schema, and no route, parameter or documented response is added.
- **RF-6:** THE SYSTEM SHALL document the behaviour in the README (where `GET /` is described) and in the architecture document.

Examples for RF-1 and RF-2:

| `Accept` | Result |
|---|---|
| `text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8` (a typical browser) | redirect (1 > 0.8) |
| `text/html` | redirect |
| `*/*` (curl and httpx defaults) | JSON (a tie) |
| none | JSON |
| `application/json` | JSON |
| `text/html;q=0.5, application/json;q=0.9` | JSON |
| `text/html, application/json` | JSON (a tie) |

## Non-functional requirements

- **RNF-1 (No regression):** all existing tests pass unchanged in what they assert, the OpenAPI snapshot test passes unchanged, and coverage stays at or above the floor.
- **RNF-2 (Tested logic):** the rule that decides "prefers HTML" is a pure function, tested first (constitution principle 4).
- **RNF-3 (No new dependency, no schema change):** no new runtime dependency and no migration.

## Edge cases

- **Case and parameters:** media types match case-insensitively (`Text/HTML`), and parameters other than `q` (`text/html;charset=utf-8`) don't affect matching. A range with `q=0` means "not acceptable".
- **Several `Accept` headers:** they are combined as one comma-separated list, as HTTP defines.
- **A query string** (`/?x=1`): it doesn't affect the decision, and the redirect goes to `/docs` without it.
- **Other methods on `/`**, including `HEAD`, `POST` and `PUT`: answer as today (405, `Allow: GET`).
- **Demo mode, rate limits (spec 003b):**
  - the redirect counts toward the per-client limit like any other request, and so does the browser's follow-up request to `/docs`, so a browser landing on `/` makes one counted request more than before;
  - a rate-limited client gets the usual 429 before any redirect or JSON.
- **Demo mode, write gate (spec 003c):** `GET /` isn't a write, so a reset doesn't hold it, as today.
- **The live checks and health probes:** `tools/live_checks smoke` sends httpx's default `Accept: */*`, so it still gets the JSON. Platform health probes use `/health`, which doesn't change.
- **An `Accept` that excludes both types** (for example `image/png`): both preferences are 0, so the JSON is returned, as today.

## Out of scope

- Content negotiation on any other route, `406 Not Acceptable`, and redirecting `/health` or the API routes.
- An HTML landing page of our own.
- Changing the JSON fields of `GET /`, or giving it a response schema.
- Moving or disabling the interactive docs.

## Completion criteria

1. **Pure rule:** tests for the rule, written first, cover every example in the table, case and parameters, `q=0`, several headers, malformed ranges and an empty header.
2. **Redirect:** route tests show `307`, `Location: /docs` and `Vary: Accept` for a browser header and for `text/html` alone. A test shows `HEAD /` still answering 405.
3. **JSON:** route tests show the unchanged JSON, also with `Vary: Accept`, for:
   - no header, `*/*`, `application/json`, a tie, a lower HTML quality, `image/png` and a malformed header;
   - demo mode, with the demo-mode fields present.
4. **Schema and checks:** the OpenAPI snapshot is unchanged, there is no migration or new dependency, and all required checks are green.
5. **Docs:** the README and the architecture document describe the behaviour.
6. **Live demo:** after the deploy, a browser opening the demo link lands on `/docs`, and `curl` and `live_checks smoke` still get the JSON.

## Open questions

None.
