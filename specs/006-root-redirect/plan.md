# Plan - 006 `GET /` for browsers

Status: approved (2026-12-07)
Spec: `specs/006-root-redirect/spec.md` (approved 2026-12-07, with change 1). No code is written in this phase.

## 0. Measured before deciding (2026-12-07)

FastAPI 0.135.1 and Starlette 1.10.0. The probes ran in a scratch script that swapped the `/` route at runtime; no project file was edited.

| Probe | Result |
|---|---|
| `root(request: Request, response: Response) -> dict[str, str] \| RedirectResponse` with `response_model=None` | The OpenAPI document is **identical** to `tests/fixtures/openapi.json`. Injected `Request`/`Response` parameters and the union annotation add nothing to the schema. |
| Returning `RedirectResponse("/docs", status_code=307, headers={"Vary": "Accept"})` | `307`, `Location: /docs`, `Vary: Accept`, empty body |
| Setting `response.headers["Vary"] = "Accept"` and returning the dict | `200`, `Vary: Accept`, same JSON |
| `/?x=1` with a browser `Accept` | `Location: /docs` (the query string is not carried over) |
| `HEAD /` | **405** today: FastAPI's `@app.get` doesn't add HEAD. This led to spec change 1: HEAD stays as today. |
| A single route serving both GET and HEAD | adds a `head` operation to the OpenAPI document (discarded) |
| A separate HEAD route with `include_in_schema=False` | schema identical, but not needed after change 1 |
| `POST /` | 405 with `Allow: GET` |
| Two `Accept` headers | `request.headers.get("accept")` returns only the first; `getlist("accept")` returns both |

## 1. Files and responsibilities

| File | Change | Responsibility | RFs |
|---|---|---|---|
| `app/services/negotiation.py` | new | Pure `prefers_html(accept_values)`, with its parsing helpers (§2) | RF-1, RF-2, RF-4, RNF-2 |
| `app/main.py` | modify | `root()` takes `Request` and `Response`. It redirects when `prefers_html(...)`, otherwise it returns the same dict as today, and sets `Vary: Accept` on both paths. A module constant `DOCS_PATH = "/docs"` is used by the JSON's `docs` field and by the redirect, so the two never drift. `response_model=None` stays. | RF-1, RF-2, RF-3, RF-5 |
| `tests/test_negotiation.py` | new | Pure-rule tests, written first | RNF-2, criterion 1 |
| `tests/test_root.py` | new | Route tests: redirect, JSON, `Vary`, HEAD and POST 405, the query string | criteria 2, 3 |
| `tests/test_demo_startup.py` | modify (one new test) | Demo mode: a browser is redirected, and `*/*` gets the JSON with `demo_notice` and `next_reset_at` | criterion 3 |
| `README.md` | modify | Where `GET /` is described (API reference and the demo notice) | RF-6 |
| `docs/architecture.md` | modify | One paragraph next to the `GET /` notice (§9), and a line in §1's component description | RF-6 |
| `AGENTS.md` | modify | The `GET /` convention line also says it redirects browsers (spec 006) | RF-6 (agent instructions stay true) |

There is no new dependency, no migration and no Docker or deploy change (RNF-3). The OpenAPI snapshot doesn't change (RF-5).

## 2. The pure rule (`negotiation.py`)

```text
MediaRange(type, subtype, q)

parse_accept(values: Sequence[str]) -> list[MediaRange]
    for each value, for each comma-separated part:
        media, *params = part.split(";")
        media = media.strip().lower()
        type, sep, subtype = media.partition("/")
        skip unless sep and type and subtype are non-empty tokens, and not (type == "*" and subtype != "*")
        q = 1.0
        for param in params: name, _, val = param.partition("=")
            if name.strip().lower() == "q":
                skip the range unless val.strip() matches ^(0(\.[0-9]{0,3})?|1(\.0{0,3})?)$   # RFC 9110 qvalue
                q = float(val)
        other parameters are ignored
        keep MediaRange(type, subtype, q)

quality(ranges, type, subtype) -> float
    exact = ranges matching type/subtype; else partial = type/*; else any = */*
    return the highest q among the most specific non-empty group, or 0.0 if none

prefers_html(values) -> bool
    ranges = parse_accept(values)
    return quality(ranges, "text", "html") > quality(ranges, "application", "json")
```

Notes:
- **Duplicate ranges of the same specificity** (for example `text/html;q=0.2, text/html`): the highest quality wins. RFC 9110 leaves this open, and this choice is deterministic and favours what the client allows.
- **Malformed input:** a range that can't be parsed, or a bad `q`, is dropped and the rest are used (RF-4). Nothing raises: the function returns a bool for any input.
- The route passes `request.headers.getlist("accept")`, so several `Accept` headers count as one list (spec edge case).

## 3. The route (`app/main.py`)

```text
DOCS_PATH = "/docs"

@app.get("/", tags=["root"], response_model=None)
def root(request: Request, response: Response) -> dict[str, str] | RedirectResponse:
    if prefers_html(request.headers.getlist("accept")):                       # RF-1
        return RedirectResponse(DOCS_PATH, status_code=307, headers={"Vary": "Accept"})
    response.headers["Vary"] = "Accept"                                       # RF-3
    info = {"name": "Service Monitoring API", "version": "1.0.0", "docs": DOCS_PATH}
    ... the demo notice as today (spec 003c RF-12) ...                        # RF-2
    return info
```

- **Order of the decision:** the redirect decision comes first, so a browser never triggers the demo notice computation. That computation reads memory only (003c), so this changes nothing observable except skipping work.
- **Middleware:** the rate-limit middleware (003b) runs before the route, so a limited client still gets 429 first. `GET` is not a write, so the 003c write gate doesn't hold it. Neither changes.
- **`/docs` and `FastAPI(docs_url=...)`:** the app uses FastAPI's default `/docs`. `DOCS_PATH` names the same value; a test checks that `app.docs_url == DOCS_PATH`.

## 4. Decisions

| # | Decision | Discarded alternative | Why |
|---|---|---|---|
| D1 | Our own small `Accept` parser, as a pure function | A library (for example `python-mimeparse`) | It needs no new dependency (RNF-3), has about 40 lines of logic and is fully testable. |
| D2 | The decision inside `root()`, with injected `Request` and `Response` | A middleware for `/` | Only one route changes. A middleware would run on every request and add a layer the rate limiter and write gate would have to be ordered against. Measured: the schema stays identical. |
| D3 | `307` with a relative `Location: /docs` | `302` or `308`, or an absolute URL | The spec fixes 307. It's temporary, keeps the method and isn't cached as permanent. A relative location works behind Render's proxies without knowing the public host. |
| D4 | `HEAD /` stays 405 (spec change 1) | A hidden HEAD route | The owner chose the smaller change: browsers use GET. |
| D5 | `getlist("accept")` | `headers.get("accept")` | `get` returns only the first header (measured), which would ignore the rest of the list. |
| D6 | The highest quality among equally specific duplicates | The first occurrence | Deterministic, and it never refuses something the client allowed. |

## 5. Test strategy

**Written first (red, then green), `tests/test_negotiation.py`:**
- each row of the spec's example table;
- an empty list, an empty string, and only spaces or commas;
- case (`Text/HTML`), parameters (`text/html;charset=utf-8`) and `q=0` for `text/html`;
- `text/*` and `application/*` specificity: `text/*;q=0.9, text/html;q=0.1` gives HTML 0.1;
- duplicates of the same specificity;
- two header values in the list;
- malformed parts dropped, with the valid ones still counted: `text/html;q=abc`, `text/html;q=1.5`, `;;;`, `html`, `*/html`, and `text/html;q=0.5, garbage`;
- `image/png` only, which gives JSON.

**Route tests, `tests/test_root.py`** (the `client` fixture, demo mode off):
- redirect: `307`, `Location: /docs`, `Vary: Accept` and an empty body, for a typical browser header and for `text/html`, with `follow_redirects=False`;
- JSON: `200`, the same three keys as today and `Vary: Accept`, for no header, `*/*`, `application/json`, a tie, a lower HTML quality, `image/png` and a malformed header;
- `/?x=1` with a browser header redirects to `/docs`;
- `HEAD /` gives 405 and `POST /` gives 405, both with `Allow: GET`;
- `app.docs_url == DOCS_PATH`.

**Demo mode** (`tests/test_demo_startup.py`, next to the existing notice tests): a browser header redirects, and `*/*` returns the JSON with `demo_notice` and `next_reset_at`.

**Unchanged:** the OpenAPI snapshot test and `test_demo_mode_off_starts_no_demo_machinery` (it calls `GET /` with httpx's default `*/*`, so it still gets the three keys).

**After the deploy (criterion 6):**
- `curl -sI -H 'Accept: text/html,application/xhtml+xml,*/*;q=0.8' <demo>/` shows `307` and `location: /docs`;
- `curl -s <demo>/` shows the JSON;
- `live_checks smoke` gives OK.

## 6. RF coverage

| RF / RNF | Plan sections |
|---|---|
| RF-1 | §2, §3 |
| RF-2 | §2, §3 |
| RF-3 | §3 |
| RF-4 | §2 |
| RF-5 | §0, §1, D2 |
| RF-6 | §1 (docs) |
| RNF-1 | §5 (existing tests and snapshot unchanged) |
| RNF-2 | §2, §5 |
| RNF-3 | §1, D1 |

## 7. Approvals needed

None: no dependency, no migration, no Docker or deploy change, no scheduler change.
