"""Checks against the live demo (spec 004 RF-5, RF-6, RF-20, RNF-2, RNF-3, RNF-5).

Usage: `python -m tools.live_checks <command> [--base URL]`

- `smoke`: `/health` is 200, `/api/v1/status` lists every seeded service, `GET /` has the
  demo notice (RNF-5). Run after every deploy.
- `latency`: one warm-up, then N sequential `GET /api/v1/status`; prints the p95 (RNF-2).
- `wake`: time from the first request to `/health` 200, for a sleeping demo (RNF-3).
- `ratelimit [--forged ADDR]`: requests until the first 429, and its `Retry-After` (RF-6).
- `seeds`: each seed answers its expected status without a redirect, and its robots.txt
  doesn't disallow `/` for `*` or for the check user agent (RF-5).

The base URL comes from `--base` or `DEMO_BASE_URL`; the seeds from `DEMO_SEED_SERVICES`
(the same JSON the demo reads). It is a measurement tool, not a test, and never prints
credentials (it uses none).
"""

from __future__ import annotations

import argparse
import math
import os
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import httpx

from app.services.demo_rules import parse_seed_list

# The checks send httpx's default user agent (app/services/monitor.py sets none).
CHECK_USER_AGENT = f"python-httpx/{httpx.__version__}"
AGENT_TOKEN = "python-httpx"
REQUEST_TIMEOUT_SECONDS = float(os.environ.get("LIVE_CHECK_TIMEOUT_SECONDS", "30"))

Clock = Callable[[], float]


# ---------------------------------------------------------------------------
# RNF-2
# ---------------------------------------------------------------------------


def p95(samples: Sequence[float]) -> float:
    """Nearest-rank 95th percentile (the 19th of 20 samples)."""
    if not samples:
        raise ValueError("no samples")
    ordered = sorted(samples)
    return ordered[math.ceil(0.95 * len(ordered)) - 1]


def latency(client: httpx.Client, base: str, count: int, clock: Clock) -> list[float]:
    url = f"{base}/api/v1/status"
    _expect_ok(client.get(url))  # warm-up, not measured
    samples: list[float] = []
    for _ in range(count):
        started = clock()
        response = client.get(url)
        samples.append(clock() - started)
        _expect_ok(response)
    return samples


def _expect_ok(response: httpx.Response) -> None:
    if response.status_code != 200:
        raise RuntimeError(f"{response.request.url.path} returned {response.status_code}")


# ---------------------------------------------------------------------------
# RNF-3, RF-20
# ---------------------------------------------------------------------------


def wake(
    client: httpx.Client, base: str, clock: Clock, *, timeout: float, poll: float = 1.0
) -> float:
    """Seconds from the first request until `/health` answers 200."""
    started = clock()
    while True:
        try:
            if client.get(f"{base}/health").status_code == 200:
                return clock() - started
        except httpx.TransportError:
            pass  # the host may drop or time out requests while it wakes
        if clock() - started > timeout:
            raise TimeoutError(f"/health not 200 within {timeout:.0f} s")
        time.sleep(poll)


# ---------------------------------------------------------------------------
# RF-6
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RateResult:
    accepted: int
    retry_after: str | None


def ratelimit(
    client: httpx.Client, base: str, *, forged: str | None, max_requests: int
) -> RateResult:
    headers = {"X-Forwarded-For": forged} if forged else {}
    for sent in range(max_requests):
        response = client.get(f"{base}/api/v1/status", headers=headers)
        if response.status_code == 429:
            return RateResult(sent, response.headers.get("retry-after"))
    return RateResult(max_requests, None)


# ---------------------------------------------------------------------------
# RF-5
# ---------------------------------------------------------------------------


def robots_disallows_root(text: str, user_agent: str) -> bool:
    """True if a group for `*` or for the check agent has `Disallow: /`."""
    token = user_agent.split("/", 1)[0].lower()
    groups: list[tuple[set[str], list[str]]] = []
    agents: set[str] = set()
    rules: list[str] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        field, value = (part.strip() for part in line.split(":", 1))
        field = field.lower()
        if field == "user-agent":
            if rules:  # a new group starts
                groups.append((agents, rules))
                agents, rules = set(), []
            agents.add(value.lower())
        elif field in ("disallow", "allow"):
            rules.append(f"{field}:{value}")
    if agents:
        groups.append((agents, rules))
    return any(
        ("*" in group_agents or token in group_agents) and "disallow:/" in group_rules
        for group_agents, group_rules in groups
    )


def check_seed(client: httpx.Client, url: str, expected_status: int) -> list[str]:
    headers = {"User-Agent": CHECK_USER_AGENT}
    problems: list[str] = []
    try:
        response = client.get(url, headers=headers, follow_redirects=False)
        if response.status_code != expected_status:
            note = " (redirects aren't followed)" if response.is_redirect else ""
            problems.append(f"status {response.status_code}, expected {expected_status}{note}")
        parsed = httpx.URL(url)
        robots = client.get(
            f"{parsed.scheme}://{parsed.netloc.decode()}/robots.txt", headers=headers
        )
    except httpx.HTTPError as exc:
        return [*problems, f"request failed: {type(exc).__name__}"]
    if robots.status_code == 200 and robots_disallows_root(robots.text, CHECK_USER_AGENT):
        problems.append("robots.txt disallows / for * or for the check user agent")
    return problems


# ---------------------------------------------------------------------------
# RNF-5
# ---------------------------------------------------------------------------


def smoke(client: httpx.Client, base: str, seed_names: Sequence[str]) -> list[str]:
    try:
        health = client.get(f"{base}/health")
        if health.status_code != 200:
            return [f"GET /health returned {health.status_code}"]
        problems: list[str] = []
        status = client.get(f"{base}/api/v1/status")
        if status.status_code != 200:
            problems.append(f"GET /api/v1/status returned {status.status_code}")
        else:
            listed = {entry.get("name") for entry in status.json().get("services", [])}
            missing = [name for name in seed_names if name not in listed]
            if missing:
                problems.append(f"GET /api/v1/status lacks seeded service(s): {', '.join(missing)}")
        root = client.get(f"{base}/")
        if root.status_code != 200:
            problems.append(f"GET / returned {root.status_code}")
        elif "demo_notice" not in root.json():
            problems.append("GET / has no demo_notice")
    except httpx.HTTPError as exc:
        return [f"request failed: {type(exc).__name__}"]
    return problems


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _seeds() -> list[tuple[str, str, int]]:
    # Parsing seeds imports the app's settings, which need a DATABASE_URL; no database is used.
    os.environ.setdefault("DATABASE_URL", "sqlite://")
    seeds, errors = parse_seed_list(os.environ.get("DEMO_SEED_SERVICES"))
    if errors:
        raise SystemExit("DEMO_SEED_SERVICES: " + "; ".join(errors))
    return [(seed.name, seed.url, seed.expected_status) for seed in seeds]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.live_checks")
    parser.add_argument("--base", default=os.environ.get("DEMO_BASE_URL", ""))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("smoke")
    sub.add_parser("seeds")
    lat = sub.add_parser("latency")
    lat.add_argument("--count", type=int, default=20)
    wk = sub.add_parser("wake")
    wk.add_argument("--timeout", type=float, default=300)
    rl = sub.add_parser("ratelimit")
    rl.add_argument("--forged")
    rl.add_argument("--max-requests", type=int, default=200)
    args = parser.parse_args(argv)
    base = args.base.rstrip("/")
    if args.command != "seeds" and not base:
        parser.error("--base or DEMO_BASE_URL is required")

    with httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS) as client:
        if args.command == "seeds":
            failed = False
            for name, url, expected in _seeds():
                problems = check_seed(client, url, expected)
                failed = failed or bool(problems)
                print(f"{name} ({url}): {'OK' if not problems else '; '.join(problems)}")
            return 1 if failed else 0
        if args.command == "smoke":
            problems = smoke(client, base, [name for name, _, _ in _seeds()])
            print("smoke: OK" if not problems else "smoke: " + "; ".join(problems))
            return 1 if problems else 0
        if args.command == "latency":
            samples = latency(client, base, args.count, time.perf_counter)
            print(
                f"latency: p95 {p95(samples) * 1000:.0f} ms over {len(samples)} requests "
                f"(min {min(samples) * 1000:.0f} ms, max {max(samples) * 1000:.0f} ms)"
            )
            return 0
        if args.command == "wake":
            seconds = wake(client, base, time.perf_counter, timeout=args.timeout)
            print(f"wake: /health 200 after {seconds:.1f} s")
            return 0
        result = ratelimit(client, base, forged=args.forged, max_requests=args.max_requests)
        print(f"ratelimit: {result.accepted} accepted, then Retry-After {result.retry_after}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
