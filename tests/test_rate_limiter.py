"""The in-memory rate limiter (spec 003b RF-4, RF-5, RF-11, RNF-2, RNF-3), injected clock."""

import threading

import pytest

from app.core.demo_settings import RateConfig
from app.services.rate_limiter import Decision, RateLimiter


def _config(**overrides: int) -> RateConfig:
    values = {
        "general_limit": 3,
        "general_window": 60,
        "write_limit": 2,
        "write_window": 30,
        "per_client_cap": 3,
        "proxy_hops": 0,
        "max_forwarded": 100,
        "ipv6_prefix": 64,
        "max_clients": 100,
        **overrides,
    }
    return RateConfig(**values)


A, B = "203.0.113.1", "203.0.113.2"


class TestLimits:
    def test_general_limit_and_window_boundaries(self) -> None:
        limiter = RateLimiter(_config())
        for t in (0.0, 1.0, 2.0):
            assert limiter.check(A, False, t).allowed
        rejected = limiter.check(A, False, 59.999)  # W − ε after the first: still counted
        assert not rejected.allowed
        assert rejected.exceeded == (("general", 3, 60),) and rejected.retry_after == 1
        assert limiter.check(A, False, 60.0).allowed  # exactly W: the first no longer counts
        assert not limiter.check(A, False, 60.5).allowed  # 1.0, 2.0 and 60.0 count
        assert limiter.check(A, False, 61.001).allowed  # W + ε after the second

    def test_retry_after_comes_from_the_oldest_request(self) -> None:
        limiter = RateLimiter(_config())
        for t in (10.0, 20.0, 30.0):
            limiter.check(A, False, t)
        assert limiter.check(A, False, 40.2).retry_after == 30  # 10 + 60 − 40.2, rounded up

    def test_write_limit_counts_only_writes(self) -> None:
        limiter = RateLimiter(_config(general_limit=100))
        assert limiter.check(A, True, 0.0).allowed
        assert limiter.check(A, False, 0.0).allowed  # a read doesn't use the write budget
        assert limiter.check(A, True, 1.0).allowed
        rejected = limiter.check(A, True, 2.0)
        assert rejected.exceeded == (("write", 2, 30),) and rejected.retry_after == 28
        assert limiter.check(A, True, 30.0).allowed  # the first write left the window

    def test_a_rejected_request_counts_nothing(self) -> None:
        limiter = RateLimiter(_config())
        for t in (0.0, 1.0, 2.0):
            limiter.check(A, False, t)
        for t in (3.0, 4.0, 5.0):
            assert not limiter.check(A, False, t).allowed
        assert limiter.check(A, False, 60.0).allowed  # only the accepted ones expired

    def test_a_write_rejected_by_the_general_limit_doesnt_count_as_a_write(self) -> None:
        limiter = RateLimiter(_config(general_limit=1, write_limit=1))
        assert limiter.check(A, False, 0.0).allowed
        rejected = limiter.check(A, True, 1.0)
        assert rejected.exceeded == (("general", 1, 60),)
        assert limiter.check(A, True, 60.0).allowed  # the write budget was never used

    def test_both_limits_are_evaluated_and_reported(self) -> None:
        limiter = RateLimiter(_config(general_limit=2, write_limit=2, write_window=90))
        limiter.check(A, True, 0.0)
        limiter.check(A, True, 10.0)
        rejected = limiter.check(A, True, 20.0)
        assert rejected.exceeded == (("general", 2, 60), ("write", 2, 90))
        assert rejected.retry_after == 70  # the largest: 0 + 90 − 20

    def test_clients_have_separate_budgets(self) -> None:
        limiter = RateLimiter(_config(general_limit=1))
        assert limiter.check(A, False, 0.0).allowed
        assert not limiter.check(A, False, 1.0).allowed
        assert limiter.check(B, False, 1.0).allowed

    def test_accepted_decision(self) -> None:
        assert RateLimiter(_config()).check(A, False, 0.0) == Decision(True)


class TestMemory:
    def test_stamps_are_bounded_by_the_limit(self) -> None:
        limiter = RateLimiter(_config(general_limit=3, write_limit=2))
        for t in range(50):
            limiter.check(A, True, float(t) * 100)
        counters = limiter.counters(A)
        assert counters is not None
        general, write = counters
        assert len(general) <= 3 and len(write) <= 2
        assert general.maxlen == 3 and write.maxlen == 2

    def test_at_the_maximum_the_client_idle_longest_is_dropped(self) -> None:
        limiter = RateLimiter(_config(max_clients=100))
        for i in range(100):
            limiter.check(f"10.0.0.{i}", False, float(i))
        limiter.check("10.0.0.0", False, 200.0)  # the oldest client is active again
        limiter.check("10.0.1.1", False, 201.0)  # a new client at the maximum
        assert limiter.tracked == 100
        assert limiter.counters("10.0.0.0") is not None
        assert limiter.counters("10.0.0.1") is None  # now the one idle longest

    def test_a_rejected_request_also_refreshes_recency(self) -> None:
        limiter = RateLimiter(_config(general_limit=1, max_clients=100))
        for i in range(100):
            limiter.check(f"10.0.0.{i}", False, float(i))
        assert not limiter.check("10.0.0.0", False, 50.0).allowed
        limiter.check("10.0.1.1", False, 51.0)
        assert limiter.counters("10.0.0.0") is not None
        assert limiter.counters("10.0.0.1") is None

    def test_sweep_empties_an_idle_limiter(self) -> None:
        limiter = RateLimiter(_config())
        for i in range(10):
            limiter.check(f"10.0.0.{i}", i % 2 == 0, float(i))
        assert limiter.sweep(30.0) == 0  # every window still holds requests
        assert limiter.sweep(100.0) == 10
        assert limiter.tracked == 0

    def test_a_new_client_is_tracked(self) -> None:
        limiter = RateLimiter(_config())
        limiter.check(A, False, 0.0)
        assert limiter.tracked == 1


class TestConcurrency:
    def test_many_threads_never_over_admit(self) -> None:
        limiter = RateLimiter(_config(general_limit=50, write_limit=50))
        allowed: list[bool] = []
        lock = threading.Lock()
        start = threading.Barrier(20)

        def burst() -> None:
            start.wait()
            for _ in range(10):
                decision = limiter.check(A, True, 1.0)
                with lock:
                    allowed.append(decision.allowed)

        threads = [threading.Thread(target=burst) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert allowed.count(True) == 50 and len(allowed) == 200


@pytest.mark.parametrize("is_write", [False, True])
def test_unknown_client_is_just_another_key(is_write: bool) -> None:
    limiter = RateLimiter(_config(general_limit=1))
    assert limiter.check("unknown", is_write, 0.0).allowed
    assert not limiter.check("unknown", is_write, 1.0).allowed
