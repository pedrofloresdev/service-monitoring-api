"""Live demo checks (spec 004 RF-5, RF-6, RF-20, RNF-2, RNF-3, RNF-5), against a mock transport."""

from collections.abc import Callable

import httpx
import pytest

from tools.live_checks import (
    CHECK_USER_AGENT,
    check_seed,
    latency,
    p95,
    ratelimit,
    robots_disallows_root,
    smoke,
    wake,
)

BASE = "https://demo.example.test"


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


# ---------------------------------------------------------------------------
# RNF-2: percentile and latency
# ---------------------------------------------------------------------------


class TestP95:
    def test_nearest_rank_of_20_samples_is_the_19th(self) -> None:
        samples = [float(i) for i in range(1, 21)]  # 1 .. 20
        assert p95(samples) == 19.0

    def test_order_doesnt_matter(self) -> None:
        assert p95([5.0, 1.0, 3.0, 2.0, 4.0]) == 5.0

    def test_empty_is_an_error(self) -> None:
        with pytest.raises(ValueError):
            p95([])


def test_latency_warms_up_then_times_each_request() -> None:
    clock = FakeClock()
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        clock.now += 0.25
        return httpx.Response(200, json={"services": []})

    with _client(handler) as client:
        samples = latency(client, BASE, 20, clock)
    assert len(samples) == 20 and len(paths) == 21  # one warm-up
    assert set(paths) == {"/api/v1/status"}
    assert samples == [pytest.approx(0.25)] * 20


def test_latency_fails_on_a_non_200() -> None:
    with _client(lambda r: httpx.Response(429)) as client, pytest.raises(RuntimeError, match="429"):
        latency(client, BASE, 20, FakeClock())


# ---------------------------------------------------------------------------
# RNF-3, RF-20: wake
# ---------------------------------------------------------------------------


def test_wake_times_from_the_first_request_until_health_is_200() -> None:
    clock = FakeClock()
    answers: list[httpx.Response | Exception] = [
        httpx.ConnectTimeout("waking"),
        httpx.Response(502),
        httpx.Response(503),
        httpx.Response(200),
    ]
    queue = iter(answers)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/health"
        clock.now += 10
        answer = next(queue)
        if isinstance(answer, Exception):
            raise answer
        return answer

    with _client(handler) as client:
        assert wake(client, BASE, clock, timeout=300, poll=0) == pytest.approx(40)


def test_wake_gives_up_after_the_timeout() -> None:
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        clock.now += 50
        return httpx.Response(503)

    with _client(handler) as client, pytest.raises(TimeoutError):
        wake(client, BASE, clock, timeout=120, poll=0)


# ---------------------------------------------------------------------------
# RF-6: rate limit
# ---------------------------------------------------------------------------


def test_ratelimit_stops_at_the_first_429_and_reports_retry_after() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-forwarded-for"))
        if len(seen) > 60:
            return httpx.Response(429, headers={"Retry-After": "42"})
        return httpx.Response(200)

    with _client(handler) as client:
        result = ratelimit(client, BASE, forged="198.51.100.9", max_requests=200)
    assert result.accepted == 60 and result.retry_after == "42" and len(seen) == 61
    assert set(seen) == {"198.51.100.9"}


def test_ratelimit_without_a_429_reports_none() -> None:
    with _client(lambda r: httpx.Response(200)) as client:
        result = ratelimit(client, BASE, forged=None, max_requests=5)
    assert result.accepted == 5 and result.retry_after is None


# ---------------------------------------------------------------------------
# RF-5: seeds
# ---------------------------------------------------------------------------


class TestRobots:
    def test_disallow_root_for_everyone(self) -> None:
        assert robots_disallows_root("User-agent: *\nDisallow: /\n", CHECK_USER_AGENT)

    def test_disallow_root_for_the_check_agent(self) -> None:
        text = "User-agent: python-httpx\nDisallow: /\n\nUser-agent: *\nDisallow:\n"
        assert robots_disallows_root(text, CHECK_USER_AGENT)

    def test_rules_for_other_agents_are_ignored(self) -> None:
        text = "User-agent: MSIECrawler\nDisallow: /\n\nUser-agent: *\nDisallow: /private/\n"
        assert not robots_disallows_root(text, CHECK_USER_AGENT)

    def test_a_group_with_several_agents(self) -> None:
        text = "User-agent: Nutch\nUser-agent: *\nDisallow: /\n"
        assert robots_disallows_root(text, CHECK_USER_AGENT)

    def test_comments_case_and_spaces(self) -> None:
        text = "# hi\nUSER-AGENT : * # all\ndisallow :  /   # everything\n"
        assert robots_disallows_root(text, CHECK_USER_AGENT)

    def test_empty_or_missing(self) -> None:
        assert not robots_disallows_root("", CHECK_USER_AGENT)


def _site(
    status: int = 200, location: str | None = None, robots: str | int = ""
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["user-agent"] == CHECK_USER_AGENT
        if request.url.path == "/robots.txt":
            if isinstance(robots, int):
                return httpx.Response(robots)
            return httpx.Response(200, text=robots)
        headers = {"Location": location} if location else {}
        return httpx.Response(status, headers=headers)

    return handler


class TestCheckSeed:
    def test_a_good_seed(self) -> None:
        with _client(_site()) as client:
            assert check_seed(client, "https://good.test/", 200) == []

    def test_a_missing_robots_file_is_fine(self) -> None:
        with _client(_site(robots=404)) as client:
            assert check_seed(client, "https://good.test/", 200) == []

    def test_a_redirect_fails(self) -> None:
        with _client(_site(301, "https://other.test/")) as client:
            assert check_seed(client, "https://good.test/", 200) == [
                "status 301, expected 200 (redirects aren't followed)"
            ]

    def test_a_wrong_status_fails(self) -> None:
        with _client(_site(403)) as client:
            assert check_seed(client, "https://good.test/", 200) == ["status 403, expected 200"]

    def test_robots_disallowing_root_fails(self) -> None:
        with _client(_site(robots="User-agent: *\nDisallow: /\n")) as client:
            assert check_seed(client, "https://good.test/", 200) == [
                "robots.txt disallows / for * or for the check user agent"
            ]

    def test_a_network_error_is_reported(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        with _client(handler) as client:
            assert check_seed(client, "https://down.test/", 200) == ["request failed: ConnectError"]


# ---------------------------------------------------------------------------
# RNF-5: smoke
# ---------------------------------------------------------------------------


def _demo(
    health: int = 200, names: tuple[str, ...] = ("Example", "IANA"), notice: bool = True
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(health, json={"status": "ok"})
        if request.url.path == "/api/v1/status":
            services = [{"name": name} for name in names]
            return httpx.Response(200, json={"services": services})
        if request.url.path == "/":
            body = {"name": "x", "demo_notice": "Demo mode"} if notice else {"name": "x"}
            return httpx.Response(200, json=body)
        return httpx.Response(404)

    return handler


class TestSmoke:
    def test_all_good(self) -> None:
        with _client(_demo()) as client:
            assert smoke(client, BASE, ["Example", "IANA"]) == []

    def test_health_not_200(self) -> None:
        with _client(_demo(health=503)) as client:
            assert smoke(client, BASE, ["Example"]) == ["GET /health returned 503"]

    def test_a_missing_seed(self) -> None:
        with _client(_demo(names=("Example",))) as client:
            assert smoke(client, BASE, ["Example", "IANA"]) == [
                "GET /api/v1/status lacks seeded service(s): IANA"
            ]

    def test_no_demo_notice(self) -> None:
        with _client(_demo(notice=False)) as client:
            assert smoke(client, BASE, ["Example"]) == ["GET / has no demo_notice"]

    def test_a_rate_limited_status_reports_the_code(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/health":
                return httpx.Response(200)
            return httpx.Response(429, json={"detail": "Rate limit exceeded"})

        with _client(handler) as client:
            assert smoke(client, BASE, ["Example"]) == [
                "GET /api/v1/status returned 429",
                "GET / returned 429",
            ]

    def test_an_unreachable_demo(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down")

        with _client(handler) as client:
            assert smoke(client, BASE, ["Example"]) == ["request failed: ConnectError"]
