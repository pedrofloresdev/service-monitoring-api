"""Pure rules of demo rate limiting and client identification (spec 003b; plan §6)."""

from __future__ import annotations

import math
import re
from collections import deque
from collections.abc import Sequence
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
from typing import Literal

UNKNOWN_CLIENT = "unknown"
LIVENESS_PATH = "/health"
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

RequestKind = Literal["liveness", "write", "read"]

_PORT = r"[1-9][0-9]{0,4}"
_BRACKETED = re.compile(rf"\[([^\]]+)\](?::({_PORT}))?")
_IPV4_WITH_PORT = re.compile(rf"([0-9.]+)(?::({_PORT}))?")


def classify(method: str, path: str) -> RequestKind:
    """Liveness (`/health`, any method), write (by method alone), or another counted request."""
    if path == LIVENESS_PATH:
        return "liveness"
    if method.upper() in WRITE_METHODS:
        return "write"
    return "read"


def strip_zone(host: str) -> str:
    return host.split("%", 1)[0]


def _port_ok(port: str | None) -> bool:
    return port is None or int(port) <= 65535


def parse_forwarded_entry(entry: str) -> str | None:
    """One `X-Forwarded-For` entry as a canonical address, or None if invalid (RF-8)."""
    if "%" in entry or not entry.isascii():
        return None
    try:
        bracketed = _BRACKETED.fullmatch(entry)
        if bracketed is not None:
            address = ip_address(bracketed.group(1))
            if isinstance(address, IPv6Address) and _port_ok(bracketed.group(2)):
                return str(address)
            return None
        if entry.count(":") >= 2:  # bare IPv6, never with a port
            return str(IPv6Address(entry))
        with_port = _IPV4_WITH_PORT.fullmatch(entry)
        if with_port is not None and _port_ok(with_port.group(2)):
            return str(IPv4Address(with_port.group(1)))
    except ValueError:
        return None
    return None


def select_forwarded(lines: Sequence[str], hops: int, max_entries: int) -> tuple[str | None, bool]:
    """The address `hops` entries from the right, and whether that entry was invalid."""
    entries = [entry.strip() for entry in ",".join(lines).split(",")]
    entries = [entry for entry in entries if entry][-max_entries:]
    if len(entries) < hops:
        return None, False
    address = parse_forwarded_entry(entries[-hops])
    return address, address is None


def client_key(address: str | None, ipv6_prefix: int) -> str:
    """The key a request is counted under (Definitions)."""
    if not address:
        return UNKNOWN_CLIENT
    try:
        parsed = ip_address(strip_zone(address))
    except ValueError:
        return UNKNOWN_CLIENT
    if isinstance(parsed, IPv4Address):
        return str(parsed)
    if parsed.ipv4_mapped is not None:
        return str(parsed.ipv4_mapped)
    return str(ip_network(f"{parsed}/{ipv6_prefix}", strict=False))


def prune(stamps: deque[float], now: float, window: float) -> None:
    """Drop requests that no longer count: exactly `window` old or older."""
    while stamps and now - stamps[0] >= window:
        stamps.popleft()


def retry_after(oldest: float, now: float, window: float) -> int:
    """Seconds until the oldest request leaves the window, rounded up, at least 1."""
    return max(1, math.ceil(oldest + window - now))


def exceeded_message(exceeded: Sequence[tuple[str, int, int]], seconds: int) -> str:
    """The 429 detail (RF-6); `exceeded` holds (name, limit, window), general first."""
    limits = " and ".join(
        f"{name} limit ({limit} requests per {window} s)" for name, limit, window in exceeded
    )
    unit = "second" if seconds == 1 else "seconds"
    return f"Rate limit exceeded: {limits}. Retry after {seconds} {unit}."
