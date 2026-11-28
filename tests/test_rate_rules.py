"""Pure rules of rate limiting and client identification (spec 003b RF-4, RF-6, RF-8, RNF-4)."""

from collections import deque

import pytest

from app.services.rate_rules import (
    UNKNOWN_CLIENT,
    classify,
    client_key,
    exceeded_message,
    parse_forwarded_entry,
    prune,
    retry_after,
    select_forwarded,
    strip_zone,
)

# ---------------------------------------------------------------------------
# Request classification (Definitions)
# ---------------------------------------------------------------------------


class TestClassify:
    @pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "DELETE", "OPTIONS"])
    def test_health_with_any_method_is_liveness(self, method: str) -> None:
        assert classify(method, "/health") == "liveness"

    @pytest.mark.parametrize("path", ["/health/", "/Health", "/healthz", "/api/v1/health"])
    def test_lookalikes_are_counted(self, path: str) -> None:
        assert classify("GET", path) == "read"

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "post"])
    def test_write_methods_on_any_path(self, method: str) -> None:
        assert classify(method, "/no/such/path") == "write"

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/"),
            ("GET", "/docs"),
            ("GET", "/openapi.json"),
            ("GET", "/favicon.ico"),
            ("HEAD", "/api/v1/status"),
            ("OPTIONS", "/api/v1/services"),
            ("TRACE", "/x"),
        ],
    )
    def test_everything_else_is_a_counted_read(self, method: str, path: str) -> None:
        assert classify(method, path) == "read"


# ---------------------------------------------------------------------------
# X-Forwarded-For entries (RF-8)
# ---------------------------------------------------------------------------


class TestParseForwardedEntry:
    @pytest.mark.parametrize(
        ("entry", "address"),
        [
            ("203.0.113.7", "203.0.113.7"),
            ("203.0.113.7:8080", "203.0.113.7"),
            ("203.0.113.7:1", "203.0.113.7"),
            ("203.0.113.7:65535", "203.0.113.7"),
            ("2001:db8::1", "2001:db8::1"),
            ("2001:DB8::A", "2001:db8::a"),
            ("[2001:db8::1]", "2001:db8::1"),
            ("[2001:db8::1]:443", "2001:db8::1"),
            ("::ffff:203.0.113.7", "::ffff:203.0.113.7"),
            ("[64:ff9b::192.0.2.1]:80", "64:ff9b::c000:201"),
        ],
    )
    def test_valid(self, entry: str, address: str) -> None:
        assert parse_forwarded_entry(entry) == address

    @pytest.mark.parametrize(
        "entry",
        [
            "203.0.113.007",  # leading zero
            "203.0.113.256",
            "203.0.113",
            "[203.0.113.7]",  # bracketed IPv4
            "[203.0.113.7]:80",
            "203.0.113.7:",  # empty port
            "203.0.113.7:0",
            "203.0.113.7:08080",  # leading zero in the port
            "203.0.113.7:65536",
            "203.0.113.7:http",
            "2001:db8:1:2:3:4:5:6:443",  # nine groups: not an address (a port needs brackets)
            "[2001:db8::1]:",
            "[2001:db8::1]:0",
            "fe80::1%eth0",  # zone ID
            "[fe80::1%eth0]:80",
            "::ffff:01.2.3.4",  # leading zero in an embedded dotted quad
            "1::2::3",
            "unknown",
            "_hidden",
            "",
            "٢٠٣.0.113.7",  # non-ASCII digits
        ],
    )
    def test_invalid(self, entry: str) -> None:
        assert parse_forwarded_entry(entry) is None


class TestSelectForwarded:
    def test_rightmost_with_one_hop(self) -> None:
        assert select_forwarded(["198.51.100.1, 203.0.113.7"], 1, 100) == ("203.0.113.7", False)

    def test_nth_from_the_right_across_lines_with_spaces_and_empty_entries(self) -> None:
        lines = ["  198.51.100.1 ,, ", "203.0.113.7,", " 192.0.2.10"]
        assert select_forwarded(lines, 2, 100) == ("203.0.113.7", False)
        assert select_forwarded(lines, 3, 100) == ("198.51.100.1", False)

    def test_only_the_last_m_entries_are_read(self) -> None:
        entries = ", ".join(f"198.51.100.{i}" for i in range(1, 21))
        assert select_forwarded([entries], 10, 10) == ("198.51.100.11", False)
        assert select_forwarded([entries], 11, 10) == (None, False)  # beyond the last M

    def test_short_header_falls_back(self) -> None:
        assert select_forwarded(["203.0.113.7"], 2, 100) == (None, False)

    def test_missing_header_falls_back(self) -> None:
        assert select_forwarded([], 1, 100) == (None, False)

    def test_invalid_selected_entry(self) -> None:
        assert select_forwarded(["203.0.113.7, garbage"], 1, 100) == (None, True)

    def test_an_invalid_entry_elsewhere_doesnt_matter(self) -> None:
        assert select_forwarded(["garbage, 203.0.113.7"], 1, 100) == ("203.0.113.7", False)


# ---------------------------------------------------------------------------
# Clients (Definitions)
# ---------------------------------------------------------------------------


class TestClientKey:
    def test_ipv4_is_a_client_by_itself(self) -> None:
        assert client_key("203.0.113.7", 64) == "203.0.113.7"

    def test_ipv4_mapped_is_the_ipv4_client(self) -> None:
        assert client_key("::ffff:203.0.113.7", 64) == "203.0.113.7"

    def test_ipv6_is_grouped_by_the_prefix(self) -> None:
        assert client_key("2001:db8:aaaa:bbbb:1::5", 64) == "2001:db8:aaaa:bbbb::/64"
        assert client_key("2001:db8:aaaa:bbbb:ffff::9", 64) == "2001:db8:aaaa:bbbb::/64"
        assert client_key("2001:db8:aaaa:bbbb:1::5", 48) == "2001:db8:aaaa::/48"
        assert client_key("2001:db8::5", 128) == "2001:db8::5/128"

    def test_embedded_ipv4_forms_other_than_mapped_stay_ipv6(self) -> None:
        assert client_key("64:ff9b::192.0.2.1", 64) == "64:ff9b::/64"  # NAT64

    def test_zone_is_removed(self) -> None:
        assert strip_zone("fe80::1%eth0") == "fe80::1"
        assert client_key("fe80::1:2%eth0", 64) == "fe80::/64"

    @pytest.mark.parametrize("address", [None, "testclient", "", "/run/app.sock"])
    def test_no_ip_address_is_the_unknown_client(self, address: str | None) -> None:
        assert client_key(address, 64) == UNKNOWN_CLIENT == "unknown"


# ---------------------------------------------------------------------------
# Sliding window, Retry-After, message (RF-4, RF-6)
# ---------------------------------------------------------------------------


class TestWindow:
    def test_a_request_counts_while_younger_than_the_window(self) -> None:
        stamps = deque([100.0])
        prune(stamps, 159.999, 60)  # W − ε
        assert list(stamps) == [100.0]

    def test_a_request_exactly_w_old_no_longer_counts(self) -> None:
        stamps = deque([100.0, 130.0])
        prune(stamps, 160.0, 60)  # W
        assert list(stamps) == [130.0]

    def test_older_requests_are_dropped(self) -> None:
        stamps = deque([100.0, 130.0])
        prune(stamps, 160.001, 60)  # W + ε for the first one
        assert list(stamps) == [130.0]


class TestRetryAfter:
    def test_rounded_up(self) -> None:
        assert retry_after(oldest=100.0, now=130.2, window=60) == 30

    def test_at_least_one_second(self) -> None:
        assert retry_after(oldest=100.0, now=159.95, window=60) == 1
        assert retry_after(oldest=100.0, now=170.0, window=60) == 1


class TestMessage:
    def test_one_limit(self) -> None:
        assert exceeded_message([("general", 60, 60)], 12) == (
            "Rate limit exceeded: general limit (60 requests per 60 s). Retry after 12 seconds."
        )

    def test_both_limits_general_first(self) -> None:
        assert exceeded_message([("general", 60, 60), ("write", 10, 30)], 25) == (
            "Rate limit exceeded: general limit (60 requests per 60 s) and "
            "write limit (10 requests per 30 s). Retry after 25 seconds."
        )

    def test_one_second(self) -> None:
        assert exceeded_message([("write", 10, 60)], 1).endswith("Retry after 1 second.")
