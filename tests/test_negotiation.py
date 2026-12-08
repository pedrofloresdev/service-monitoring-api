"""The rule that decides whether a client prefers HTML (spec 006 RF-1, RF-2, RF-4; plan §2)."""

import pytest

from app.services.negotiation import MediaRange, parse_accept, prefers_html, quality

BROWSER = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"


class TestSpecExamples:
    @pytest.mark.parametrize(
        ("accept", "expected"),
        [
            (BROWSER, True),
            ("text/html", True),
            ("*/*", False),
            ("application/json", False),
            ("text/html;q=0.5, application/json;q=0.9", False),
            ("text/html, application/json", False),
        ],
    )
    def test_table(self, accept: str, expected: bool) -> None:
        assert prefers_html([accept]) is expected

    def test_no_header(self) -> None:
        assert prefers_html([]) is False


class TestEmptyAndOdd:
    @pytest.mark.parametrize("value", ["", "   ", ",", " , ,, "])
    def test_empty_values_are_json(self, value: str) -> None:
        assert prefers_html([value]) is False

    def test_neither_type_is_json(self) -> None:
        assert prefers_html(["image/png"]) is False


class TestMatching:
    def test_case_insensitive(self) -> None:
        assert prefers_html(["Text/HTML"]) is True

    def test_other_parameters_are_ignored(self) -> None:
        assert prefers_html(["text/html;charset=utf-8"]) is True
        assert prefers_html(["text/html; level=1 ; Q=0.4, application/json;q=0.3"]) is True

    def test_q_zero_means_not_acceptable(self) -> None:
        assert prefers_html(["text/html;q=0, */*;q=0.1"]) is False

    def test_most_specific_range_wins(self) -> None:
        ranges = parse_accept(["text/*;q=0.9, text/html;q=0.1"])
        assert quality(ranges, "text", "html") == pytest.approx(0.1)
        assert quality(parse_accept(["text/*;q=0.9"]), "text", "html") == pytest.approx(0.9)
        assert quality(parse_accept(["application/*;q=0.7, */*"]), "application", "json") == (
            pytest.approx(0.7)
        )

    def test_highest_quality_among_duplicates(self) -> None:
        assert quality(parse_accept(["text/html;q=0.2, text/html"]), "text", "html") == 1.0

    def test_several_header_values_count_as_one_list(self) -> None:
        assert prefers_html(["text/html;q=0.1", "application/json"]) is False
        assert prefers_html(["application/json;q=0.1", "text/html"]) is True

    def test_missing_range_is_zero(self) -> None:
        assert quality(parse_accept(["application/json"]), "text", "html") == 0.0


class TestMalformed:
    @pytest.mark.parametrize(
        "part",
        ["text/html;q=abc", "text/html;q=1.5", "text/html;q=-1", ";;;", "html", "*/html", "/"],
    )
    def test_bad_parts_are_dropped(self, part: str) -> None:
        assert parse_accept([part]) == []

    def test_valid_parts_still_count(self) -> None:
        assert prefers_html(["text/html;q=0.5, garbage, application/json;q=abc"]) is True

    @pytest.mark.parametrize("q", ["0", "0.", "0.5", "0.123", "1", "1.", "1.0", "1.000"])
    def test_rfc_qvalues_are_accepted(self, q: str) -> None:
        assert parse_accept([f"text/html;q={q}"]) == [MediaRange("text", "html", float(q))]

    @pytest.mark.parametrize("q", ["0.1234", "1.001", "2", ".5", "1e0", "nan", ""])
    def test_other_qvalues_drop_the_range(self, q: str) -> None:
        assert parse_accept([f"text/html;q={q}"]) == []
