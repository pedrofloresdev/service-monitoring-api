# 003b - Demo mode: rate limiting and client identification — technical plan

Status: approved (2026-11-28; no ask-first approvals needed)
Spec: `specs/003b-rate-limiting/spec.md` (approved 2026-11-24; no open questions)
Base: branch `feature/003b-rate-limiting`, from `master` at `49c60d7` (003a, 003d and 003c merged)

## 1. Pre-plan measurements (scratch only, no project files changed)

| Probe | Result | Consequence |
|---|---|---|
| uvicorn 0.42.0 `Config` | `proxy_headers=True` and `access_log=True` by default | `demo_server_options` (003d's single place) adds `proxy_headers=False` and `access_log=False` (RF-2). Demo-off options are unchanged (RNF-1) |
| Starlette 1.10 `TestClient(app, client=(host, port))` | Supported; the address reaches `scope["client"]`, IPv6 included | Tests inject client addresses instead of relying on `testclient`, which would be the `unknown` client (RNF-8) |
| A raw ASGI response to `HEAD` (`http.response.start` with headers, then an empty `http.response.body`) | `429`, `retry-after` and `content-type` kept, body `b""` | The 429 is sent with raw ASGI messages; `HEAD` gets the same status and headers with no body (RF-6) |
| Python 3.11 `ipaddress.ip_address` | Rejects `01.2.3.4`, `1.2.3.256`, `1.2.3`, `1::2::3` and `::ffff:01.2.3.4` (a leading zero in an embedded quad); accepts `2001:DB8::1` (uppercase) and `::ffff:1.2.3.4` (exposes `.ipv4_mapped`); **accepts** `fe80::1%eth0` (a zone ID) | Strict IPv4 and RFC 4291 IPv6 parsing reuse the standard library. A zone ID (`%`) is rejected explicitly in `X-Forwarded-For` entries and stripped from the connection address (RF-8, Definitions). `ip_network(f"{addr}/{P}", strict=False)` gives the IPv6 group |
| Existing hook points | `service_writes._check_create_caps` has the comment "Spec 003b inserts its per-client cap check here"; `cap_guard` takes a PostgreSQL advisory lock, or a thread lock on other databases; `ResetCoordinator.on_committed` is the 003c notification list; `app/main.py` adds `DemoWriteGateMiddleware` with a note that 003b adds its middleware after it | Every 003b change plugs into an existing seam |

## 2. Approach

1. **Settings:** nine `DEMO_RATE_*` / `DEMO_*` settings in a `RateConfig`, validated with the others by `validate_demo_settings` (so 003d's start command reports them together). The per-client cap is checked against 003a's global cap, and the error names both variables (RF-1).
2. **Server options:** `demo_server_options` adds `proxy_headers=False` and `access_log=False` (RF-2). RF-3 relies on 003d's start marker, so no second check is added.
3. **Pure functions** (`app/services/rate_rules.py`, tests first, RNF-4):
   - request classification (liveness, counted, write);
   - `X-Forwarded-For` parsing and entry selection;
   - zone stripping and client grouping;
   - the sliding-window evaluation, `Retry-After` and the 429 message.
4. **Rate limiter** (`app/services/rate_limiter.py`): in memory, with its own `threading.Lock`. It holds an `OrderedDict` of clients ordered by their last request, two bounded deques per client (at most L timestamps each), LRU eviction at the maximum tracked clients, lazy pruning, and a `sweep()`. `check(client, is_write, now)` returns at once, never waits, and counts only accepted requests (RF-4, RF-5, RF-11, RNF-2, RNF-3).
5. **Middleware** (`RateLimitMiddleware`, pure ASGI): added after the write gate in `app/main.py`, so it is outer to it and runs first (RF-7). For a counted request it resolves the client (RF-8), stores the key in `scope["state"]["demo_client"]`, and either sends the 429 itself or passes the request on. A limiter error is logged without the address, and the request passes uncounted (fail open, RF-13). It passes everything through while demo mode is off (RF-14).
6. **Per-client cap and attribution** (`app/services/demo_attribution.py`): an in-memory map from service id to client, with counts per client.
   - The cap is checked in the RF-16 order (global, per-client, per-host) before the DNS lookup, and again inside 003a's atomic step.
   - That step now always takes a process-wide lock in demo mode, plus the advisory lock on PostgreSQL. So the re-checks, the store, the commit and the attribution record are one serialized step.
   - Deletes remove attribution inside the same kind of step, and a committed reset clears it through `on_committed` (RF-9, RF-10).
7. **Wiring:** in demo mode, the lifespan builds the limiter and the attribution store, publishes them as module globals, registers `attribution.clear` with the reset coordinator, and adds the sweep job to the demo scheduler. At shutdown it clears them.
8. **Docs and benchmarks:**
   - architecture §10 "Rate limiting and client identification", a README summary, the SPEC scope line and `.env.example` (RF-15);
   - `tools/rate_benchmark.py` for RNF-5.

## 3. Files

| File | Change | Responsibility | RF |
|---|---|---|---|
| `app/core/demo_settings.py` | modify | `RawDemoSettings` gains the nine settings; `RateConfig`; `load_rate_config(global_cap: int \| None)`; `validate_demo_settings()` returns `(DemoConfig, LockConfig, ResetConfig, RateConfig)` and passes the global cap when 003a's settings are valid | RF-1 |
| `app/serve.py` | modify | `demo_server_options` adds `proxy_headers=False`, `access_log=False`; the unpacking of `validate_demo_settings` follows the 4-tuple | RF-2 |
| `app/services/rate_rules.py` | create | Pure functions (§6) | RF-4, RF-6, RF-8, Definitions |
| `app/services/rate_limiter.py` | create | `RateLimiter` (§4.3, §7.2), `Decision`, the module global `limiter: RateLimiter \| None` | RF-4, RF-5, RF-11, RNF-2, RNF-3 |
| `app/services/rate_middleware.py` | create | `RateLimitMiddleware` (§7.1), client resolution from `scope`, throttled invalid-entry warning, 429 sending, fail-open | RF-4, RF-6, RF-7, RF-8, RF-12, RF-13, RF-14 |
| `app/services/demo_attribution.py` | create | `Attribution` (`count(client)`, `record(service_id, client)`, `remove(service_id)`, `clear()`), the module global `attribution: Attribution \| None` | RF-9, RF-10, RF-11 |
| `app/services/service_writes.py` | modify | `create_service(db, payload, client=None)`: per-client check between the global and per-host caps, first and in the atomic re-check, then `record` after the commit inside the guard. `cap_guard` always takes the process lock when active (renamed `_cap_process_lock`), plus the advisory lock on PostgreSQL. `delete_service` in demo mode commits inside `cap_guard` and removes attribution there. New message `Demo limit reached: at most <C> visitor services per client.` | RF-9, RF-10 |
| `app/api/v1/services.py` | modify | `create_service` reads the client key from `request.state` (set by the middleware; `None` when demo mode is off) and passes it on. No other route changes | RF-9 |
| `app/workers/demo_jobs.py` | modify | `add_sweep_job(sweep, seconds)`: an interval job in the demo scheduler. Its failures are logged and never touch requests | RF-11 |
| `app/main.py` | modify | `app.add_middleware(RateLimitMiddleware)` after the gate (so it is outermost). Lifespan in demo mode: `load_rate_config`, build the limiter and attribution, `coordinator.on_committed.append(attribution.clear)`, `add_sweep_job(limiter.sweep, general_window)`. Shutdown clears both globals | RF-7, RF-10, RF-11, RF-14 |
| `.env.example` | modify | The nine settings, commented | RF-1, RF-15 |
| `docs/architecture.md` | modify | New §10 "Rate limiting and client identification (spec 003b)"; pointers from §7 (the per-client cap in the error order), §8 (server options) and §9 (attribution cleared by a reset); trade-offs move to §11 | RF-15 |
| `docs/SPEC.md`, `README.md` | modify | A scope line; the README "Running a public demo" section gains a "Rate limits" summary and settings table, and its "not ready" warning is replaced by the remaining deployment notes | RF-15 |
| `tools/rate_benchmark.py` | create | In-process p95 of client resolution + `check`, memory growth for 10,000 clients (tracemalloc), and shrink to empty after the windows (injected clock) | RNF-5 |
| `tests/test_rate_rules.py` | create | Pure functions, tests first | RF-4, RF-6, RF-8 |
| `tests/test_rate_limiter.py` | create | Window boundaries, counting, eviction, sweep, concurrency | RF-4, RF-5, RF-11, RNF-3 |
| `tests/test_rate_middleware.py` | create | ASGI behaviour with injected client addresses and an injected clock: classification, 429 body and headers, `HEAD`, precedence over the write gate and a reset, hops, fail-open, demo off | RF-4 to RF-8, RF-12 to RF-14 |
| `tests/test_demo_attribution.py` | create | The store and its integration in creates, deletes and resets | RF-9, RF-10 |
| `tests/test_demo_writes.py` | modify | The per-client 409 in the RF-16 order (global → per-client → per-host), at and above the boundary | RF-9 |
| `tests/test_demo_settings.py`, `tests/test_serve.py`, `tests/test_demo_startup.py` | modify | Settings, server options on and off, lifespan wiring | RF-1, RF-2, RF-14 |
| `tests/postgres/test_demo_concurrency.py` | modify | Concurrent creates from one client never exceed the per-client cap (advisory lock + process lock) | RF-9, RNF-3 |

No migration, no new dependency, no Docker or compose change.

## 4. Configuration and state

### 4.1 Settings (read only while demo mode is on; strict decimal integers as in 003a)

| Variable | Default | Valid | Field |
|---|---|---|---|
| `DEMO_RATE_GENERAL_LIMIT` | 60 | 1–1000 | `general_limit` |
| `DEMO_RATE_GENERAL_WINDOW_SECONDS` | 60 | 1–3600 | `general_window` |
| `DEMO_RATE_WRITE_LIMIT` | 10 | 1–1000 | `write_limit` |
| `DEMO_RATE_WRITE_WINDOW_SECONDS` | 60 | 1–3600 | `write_window` |
| `DEMO_PER_CLIENT_VISITOR_CAP` | 3 | 1–1000, and ≤ `DEMO_GLOBAL_VISITOR_CAP`, otherwise `DEMO_PER_CLIENT_VISITOR_CAP (<c>) must not be greater than DEMO_GLOBAL_VISITOR_CAP (<g>)` | `per_client_cap` |
| `DEMO_TRUSTED_PROXY_HOPS` | 0 | 0–10 | `proxy_hops` |
| `DEMO_MAX_FORWARDED_ENTRIES` | 100 | 10–1000 | `max_forwarded` |
| `DEMO_IPV6_PREFIX_LENGTH` | 64 | 32–128 | `ipv6_prefix` |
| `DEMO_RATE_MAX_CLIENTS` | 10000 | 100–100000 | `max_clients` |

### 4.2 Stored state
None (RF-11, RF-12): no migration, and no addresses in the database.

### 4.3 In-memory state

| Owner | State | Guarded by |
|---|---|---|
| `RateLimiter` | `OrderedDict[str, Counters]`, ordered by last request (most recent last); `Counters = (general: deque[float](maxlen=general_limit), write: deque[float](maxlen=write_limit))` | its own `threading.Lock`, held only for in-memory work, never across I/O |
| `Attribution` | `owner: dict[int, str]` (service id → client) and `counts: Counter[str]` | its own small lock for data safety; check-then-record is serialized by the cap process lock (§7.3) |
| middleware | `_last_invalid_warning: float` (monotonic) for the once-a-minute warning | the limiter lock is not needed (a benign race at most logs twice) |

## 5. Responses and messages (exact)

| Situation | Response |
|---|---|
| A limit is reached | `429`, `Retry-After: <S>`, `content-type: application/json`, body `{"detail": "Rate limit exceeded: <limits>. Retry after <S> second(s)."}`. `<limits>` is `general limit (<L> requests per <W> s)` and/or `write limit (<L> requests per <W> s)`, joined by ` and `, general first. `second` when S = 1, otherwise `seconds`. `HEAD`: the same status and headers, empty body |
| Per-client cap | `409 {"detail": "Demo limit reached: at most <C> visitor services per client."}` |
| Invalid selected `X-Forwarded-For` entry | WARNING `Ignored an invalid X-Forwarded-For entry; using the connection address` at most once a minute (no address) |
| Limiter error | ERROR `Rate limiter failed; request processed without rate limiting` (with the traceback, no address) |
| Sweep error | ERROR `Rate limiter sweep failed` |

## 6. Pure logic functions (`app/services/rate_rules.py`)

| Function | Signature | Rule |
|---|---|---|
| `classify` | `(method: str, path: str) -> Literal["liveness", "write", "read"]` | `path == "/health"` (exact, query excluded since the ASGI path has none) → liveness, any method. Else POST/PUT/PATCH/DELETE → write. Else read (GET, HEAD, OPTIONS, anything else) |
| `strip_zone` | `(host: str) -> str` | Removes `%zone` from an address text |
| `parse_forwarded_entry` | `(entry: str) -> str \| None` | Strict: `a.b.c.d` with an optional `:port`, no brackets; IPv6 bare, or `[v6]` with an optional `:port`. A port is 1–65535 with no leading zero, and is removed. An empty port, brackets around IPv4, a zone (`%`) or anything else → `None`. Validated with `ipaddress` (§1). Returns the canonical address text |
| `select_forwarded` | `(lines: Sequence[str], hops: int, max_entries: int) -> tuple[str \| None, bool]` | Joins the lines with `,`, splits, trims, drops empty entries, keeps the last `max_entries`, takes the `hops`-th from the right. Returns `(address, invalid)`: `(None, False)` when there are fewer entries than `hops`; `(None, True)` when the selected entry is invalid |
| `client_key` | `(address: str \| None, ipv6_prefix: int) -> str` | `None` or not an IP → `"unknown"`. IPv4 → itself. IPv4-mapped IPv6 → the IPv4. Other IPv6 → `"<network>/<P>"` from `ip_network(..., strict=False)` |
| `prune` | `(stamps: deque[float], now: float, window: float) -> None` | Pops from the left while `now − t >= window` (a request exactly W old no longer counts) |
| `retry_after` | `(oldest: float, now: float, window: float) -> int` | `max(1, ceil(oldest + window − now))` |
| `exceeded_message` | `(exceeded: Sequence[tuple[str, int, int]], seconds: int) -> str` | The §5 body text |

## 7. Algorithms (pseudocode)

### 7.1 Middleware (RF-4, RF-6, RF-7, RF-8, RF-13, RF-14)
```
RateLimitMiddleware(app)(scope, receive, send):
  current = rate_limiter.limiter
  if current is None or scope.type != "http": return await app(...)       # demo off, non-HTTP
  kind = classify(scope.method, scope.path)
  if kind == "liveness": return await app(...)                           # never counted
  try:
    address = resolve_address(scope, config)                             # §7.4
    client = client_key(address, config.ipv6_prefix)
    decision = current.check(client, kind == "write", monotonic())       # no await, no wait (RNF-2)
  except Exception:
    log ERROR (no address); return await app(...)                         # fail open, uncounted (RF-13)
  scope.state["demo_client"] = client                                    # for the per-client cap
  if decision.allowed: return await app(scope, receive, send)            # counted already (RF-5)
  await send_429(scope, send, decision)                                  # before routing and error handling
```
It sits outermost among the app's middleware, added after `DemoWriteGateMiddleware`, so a 429 is never held by a reset (RF-7).

### 7.2 Rate limiter (RF-4, RF-5, RF-11)
```
check(client, is_write, now) -> Decision:
  with lock:
    counters = clients.get(client)
    if counters is None:
      if len(clients) >= max_clients: clients.popitem(last=False)         # longest without a request
      counters = clients[client] = Counters(...)
    else:
      clients.move_to_end(client)                                         # any request refreshes recency
    prune(counters.general, now, Wg); if is_write: prune(counters.write, now, Ww)
    exceeded = []
    if len(general) >= Lg: exceeded.append(("general", Lg, Wg, general[0]))
    if is_write and len(write) >= Lw: exceeded.append(("write", Lw, Ww, write[0]))   # both evaluated
    if exceeded:
      if not general and not write: del clients[client]
      return Decision(False, exceeded, max(retry_after(t0, now, W) for ...))   # nothing counted
    general.append(now); if is_write: write.append(now)                  # counted only when accepted
    return Decision(True)

sweep(now):
  with lock:
    for client in list(clients): prune both; if both empty: del clients[client]
```
Each deque has a `maxlen` equal to its limit, so memory per client is bounded even if pruning lags (RF-11). The lock is held only for in-memory work, so `check` never waits for the database or the cap step (RNF-2, P2).

### 7.3 Per-client cap and attribution (RF-9, RF-10)
```
create_service(db, payload, client):
  ... RF-12/RF-13 as today ...
  _check_create_caps(db, demo, host, client)       # global → per-client → per-host, before DNS
  ensure_registration_allowed(...); duplicate check
  with cap_guard(db, active=True):                 # process lock + advisory lock on PostgreSQL
    _check_create_caps(db, demo, host, client)     # the same order
    add service; commit (or DuplicateUrl)
    if attribution and client: attribution.record(service.id, client)   # inside the step, after commit

_check_per_client(demo, client):
  if attribution and client and attribution.count(client) >= rate.per_client_cap: raise DemoCapReached(...)

delete_service(db, id)  (demo mode):
  ... 404, 403 as today ...
  with cap_guard(db, active=True): delete; commit; attribution.remove(id)

reset committed (003c on_committed, gate closed and drained): attribution.clear()
```
- A failed create or delete changes no attribution: `record` and `remove` run only after a successful commit.
- Updates never touch attribution (U1). Host-changing updates already use `cap_guard`, which now includes the process lock.

### 7.4 Client address (RF-8)
```
resolve_address(scope, config):
  peer = strip_zone(scope.client[0]) if scope.client else None
  if config.proxy_hops == 0: return peer                                # X-Forwarded-For ignored
  lines = [value for name, value in scope.headers if name == b"x-forwarded-for"]   # every line, in order
  selected, invalid = select_forwarded(lines, config.proxy_hops, config.max_forwarded)
  if invalid: warn at most once a minute (no address)
  return selected or peer
```

## 8. Rendering / UI behavior
- No new endpoints and no schema change. The 429 is produced by middleware, outside routing, so the OpenAPI document is identical (RNF-1).
- The per-client 409 uses the existing 409 path of the create route.
- With demo mode on, the server writes no access log (RF-2, RF-12). Application logs never contain client addresses.

## 9. Technical decisions

| ID | Decision | Discarded alternative | Why |
|---|---|---|---|
| D1 | Sliding-window log with a deque of at most L timestamps per limit and client | A fixed window counter; a token bucket | The spec defines a sliding window over accepted requests, with `Retry-After` from the oldest timestamp; a bounded deque gives exactly that, with the stated memory bound |
| D2 | One `threading.Lock` in the limiter, called synchronously from the middleware | An `asyncio.Lock`; a lock-free structure | `check` is pure in-memory work (microseconds) with no `await`, so it never yields; the sweep runs in a scheduler thread, so a thread lock is needed anyway. No wait beyond the lock's brief hold (RNF-2) |
| D3 | `OrderedDict` with `move_to_end` for LRU eviction | Periodic eviction by scanning | O(1) per request; evicts "tracked longest without a request" exactly (RF-11) |
| D4 | Pure ASGI middleware added after the write gate (outermost) | A FastAPI dependency; `BaseHTTPMiddleware` | It must run before routing, error handling and 003c's gate (RF-4, RF-7). Pure ASGI also lets `HEAD` get headers without a body |
| D5 | The client key travels in `scope["state"]["demo_client"]` to the create route | Re-resolving the client in the route | One resolution per request; the route stays thin; `request.state` is Starlette's standard per-request storage |
| D6 | Attribution in memory, serialized with the cap step by a process lock taken inside `cap_guard` for every demo create, host-changing update and delete | A database table for attribution; reusing the limiter lock | The spec wants memory-only state (RF-11, RF-12) and one serialized step (RF-9, P2). A separate lock keeps the limiter from ever waiting on the cap step |
| D7 | The sweep as a job in 003c's demo scheduler | An asyncio background task; a dedicated thread | The demo scheduler already exists, runs only in demo mode and is stopped on lock loss and shutdown (003d, 003c) |
| D8 | `X-Forwarded-For` parsing on top of `ipaddress`, with an explicit regex for ports and brackets | A hand-written IP parser | The standard library already enforces strict IPv4 and RFC 4291 IPv6 (§1); only the port, bracket and zone rules need custom code |
| D9 | Benchmarks as an in-process script | A load test against the running server | RNF-5 measures the limiter's added cost and memory; an in-process script isolates them and is reproducible without network noise |

## 10. Test strategy

Tests are written first for `rate_rules`, the limiter and the attribution store. Time uses an injected monotonic clock, never real waiting (RNF-4). Client addresses are injected with `TestClient(client=...)` or a hand-built ASGI scope (RNF-8).

| Req | Tests |
|---|---|
| RF-1 | `test_demo_settings.py`: defaults; each range; strict integers; per-client > global names both variables; combined with 003a, 003d and 003c errors; ignored while demo mode is off. `test_serve.py`: the start command reports them |
| RF-2 | `test_serve.py`: demo options include `proxy_headers False` and `access_log False`; demo-off options are unchanged |
| RF-3 | Relies on 003d's marker tests (unchanged) |
| RF-4, RF-5 | `test_rate_limiter.py`: each limit at W − ε (still limited), W (accepted) and W + ε; a 429 counts nothing; a write rejected by the general limit doesn't count toward the write limit; both limits evaluated and named |
| RF-6 | `test_rate_rules.py` (`retry_after`, message: one limit, both, S = 1). `test_rate_middleware.py`: exact body and `Retry-After`; `HEAD` 429 with `Retry-After` and no body |
| RF-7 | `test_rate_middleware.py` with the real app stack: a 429 while the write gate is closed (a reset running) is answered at once; a 429 comes before 404/403/409/422; a rate-limited write never reaches the gate (gate spy) |
| RF-8 | `test_rate_rules.py`: 0 hops with a forged header; N hops with several lines, spaces, empty entries, more than M entries, IPv4 and bracketed IPv6 ports, an embedded dotted quad, uppercase hex, leading zeros, ports `0` and `08080`, an empty port, a short header, an invalid entry, a zone ID. `test_rate_middleware.py`: a connection address with a zone, IPv4-mapped, IPv6 grouping at the prefix, `unknown`; the warning at most once a minute with no address |
| RF-9 | `test_demo_writes.py`: the per-client 409 body; order global → per-client → per-host; at and above the boundary; another client is still allowed. `tests/postgres/test_demo_concurrency.py`: concurrent creates from one client never exceed the cap |
| RF-10 | `test_demo_attribution.py`: recorded only on a committed create (not on 409/422/DB error); removed on a committed delete (also when another client deletes); unchanged by updates; cleared by a committed reset, not by a failed one |
| RF-11 | `test_rate_limiter.py`: eviction of the longest-idle client at the maximum; attribution untouched by eviction; lazy pruning; `sweep` empties an idle limiter; deque bounded by L |
| RF-12 | `test_rate_middleware.py`: no log record contains the client address (caplog scan) for the warning, the fail-open error and the sweep error |
| RF-13 | `test_rate_middleware.py`: a limiter that raises → ERROR logged without the address, request processed, nothing counted |
| RF-14 | `test_rate_middleware.py` and `test_demo_startup.py`: demo mode off → no limiter, no attribution, no 429 even after many requests, client never resolved |
| RF-15 | Docs checked by `/sdd-validate`; the `.env.example` test |
| RNF-1 | The existing suite and the OpenAPI snapshot |
| RNF-2, RNF-3 | `test_rate_limiter.py`: many threads calling `check` concurrently keep exact counts (no over-admission); `check` never blocks on the cap process lock (held in another thread during the test) |
| RNF-5 | `python -m tools.rate_benchmark`, recorded in validation.md |

Manual run against the compose stack (validation): requests sent from a container on the compose network (so each container has its own address), and with `DEMO_TRUSTED_PROXY_HOPS=1` plus `X-Forwarded-For` to simulate several clients. It shows a 429 with `Retry-After` and passing again after the window, and the per-client 409 released on delete.

## 11. Risks

| Risk | Mitigation |
|---|---|
| Docker Desktop / WSL port publishing makes every local request share the gateway address | Manual runs use a container on the compose network or hops = 1 (spec edge case) |
| A limiter bug disables limits (fail open) | Accepted by the spec (RF-13); logged as an error on every failure |
| The cap process lock adds contention to creates and deletes in demo mode | Creates and deletes are rare and capped; the lock is held only for re-checks and the commit, never for DNS |
| Maximum settings use several GB of memory | Documented worst case (RF-11); defaults stay small and the benchmark checks them |
| A misconfigured hop count lets clients forge their identity or merges everyone | Documented setup (RF-15); invalid entries fall back and warn |

## 12. Approvals needed
None of the ask-first kinds: no new dependency, no schema change, no Docker or deploy file change, no file deletion. The server options change lives in `app/serve.py` (003d's single place for them), as the spec requires (RF-2, RNF-6).

## 13. RF coverage matrix

| Req | Plan sections |
|---|---|
| RF-1 | §3 `demo_settings.py`, §4.1 |
| RF-2 | §1, §3 `serve.py` |
| RF-3 | §2.2 (003d marker) |
| RF-4 | §6 `classify`, `prune`, §7.1, §7.2, D1 |
| RF-5 | §7.2 (counted only when accepted) |
| RF-6 | §5, §6 `retry_after`, `exceeded_message`, §1 (`HEAD`) |
| RF-7 | §7.1 placement, D4 |
| RF-8 | §6 `parse_forwarded_entry`, `select_forwarded`, `client_key`, §7.4, D8 |
| RF-9 | §3 `service_writes.py`, `demo_attribution.py`, §5, §7.3, D6 |
| RF-10 | §7.3 |
| RF-11 | §4.3, §7.2, D3, D7 |
| RF-12 | §5 (messages without addresses), §8, RF-2 options |
| RF-13 | §7.1 fail-open |
| RF-14 | §7.1 (no limiter), §3 `main.py` |
| RF-15 | §3 docs rows |
| RNF-1 | §8, §10 |
| RNF-2 | §7.2, D2 |
| RNF-3 | §4.3, §7.3, D2, D6 |
| RNF-4 | §6, §10 |
| RNF-5 | §3 `tools/rate_benchmark.py`, D9 |
| RNF-6 | §3 `serve.py` |
| RNF-7 | §10 |
| RNF-8 | §10 (each listed item mapped) |
