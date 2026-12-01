"""Pure helpers of the RNF-1/RNF-2 measurement tool (spec 005, plan §10)."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from tools.retention_bench import EndLine, gap_violations, parse_end_line, report, sample

T0 = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def at(*seconds: float) -> list[datetime]:
    return [T0 + timedelta(seconds=s) for s in seconds]


class TestEndLine:
    def test_parses_each_outcome(self) -> None:
        line = (
            "2026-11-30 12:00:00 [INFO] app.services.retention: Metrics cleanup completed: "
            "deleted=1000000 cutoff=2026-10-31T12:00:00Z duration=113.7s"
        )
        assert parse_end_line(line) == EndLine("completed", 1000000, 113.7)
        early = "Metrics cleanup stopped early: deleted=5 cutoff=x duration=3600.2s"
        assert parse_end_line(early) == EndLine("stopped early", 5, 3600.2)
        failed = "Metrics cleanup failed: deleted=0 cutoff=x duration=0.0s error=OperationalError"
        assert parse_end_line(failed) == EndLine("failed", 0, 0.0)

    def test_other_lines(self) -> None:
        assert parse_end_line("Metrics cleanup started: cutoff=2026-10-31T12:00:00Z") is None
        assert parse_end_line("Scheduler started") is None


class TestGaps:
    def test_on_rhythm(self) -> None:
        assert gap_violations({1: at(0, 10, 20.5, 29), 2: at(5, 15)}) == []

    def test_a_late_and_an_early_check(self) -> None:
        problems = gap_violations({3: at(0, 10, 22.5, 25)})
        assert problems == ["service 3: gap 12.5 s at 12:00:22", "service 3: gap 2.5 s at 12:00:25"]

    def test_unordered_input_is_sorted(self) -> None:
        assert gap_violations({1: at(20, 0, 10)}) == []


def test_sample_once_a_second_until_done(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tools.retention_bench.time.sleep", lambda s: None)
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200)

    rounds = iter([False, False, True])
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        timings = sample(client, "http://app.test", lambda: next(rounds))
    assert paths == ["/health", "/api/v1/status"] * 2
    assert [len(v) for v in timings.values()] == [2, 2]


def test_sample_fails_on_a_non_200(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tools.retention_bench.time.sleep", lambda s: None)
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503))) as client:
        with pytest.raises(RuntimeError, match="503"):
            sample(client, "http://app.test", lambda: False)


def test_report() -> None:
    line = report("baseline", {"/health": [0.001] * 20, "/api/v1/status": [0.5] * 19 + [0.9]})
    assert line == "baseline: /health p95 1 ms over 20; /api/v1/status p95 500 ms over 20"
