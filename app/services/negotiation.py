"""Does a client prefer HTML to JSON? Pure `Accept` rules (spec 006 RF-1, RF-2, RF-4; plan §2).

Quality values follow RFC 9110: for each media type, the quality of the most specific
matching range (`type/subtype`, else `type/*`, else `*/*`), 0 when none matches. Malformed
ranges are dropped; nothing here raises.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

_TOKEN = re.compile(r"[!#$%&'*+\-.^_`|~0-9a-z]+")
_QVALUE = re.compile(r"0(\.[0-9]{0,3})?|1(\.0{0,3})?")


@dataclass(frozen=True)
class MediaRange:
    type: str
    subtype: str
    q: float


def parse_accept(values: Sequence[str]) -> list[MediaRange]:
    """Every valid range of every `Accept` header value, in order."""
    ranges: list[MediaRange] = []
    for value in values:
        for part in value.split(","):
            parsed = _parse_range(part)
            if parsed is not None:
                ranges.append(parsed)
    return ranges


def _parse_range(part: str) -> MediaRange | None:
    media, *params = part.split(";")
    type_, sep, subtype = media.strip().lower().partition("/")
    if not (sep and _TOKEN.fullmatch(type_) and _TOKEN.fullmatch(subtype)):
        return None
    if type_ == "*" and subtype != "*":
        return None
    q = 1.0
    for param in params:
        name, _, raw = param.partition("=")
        if name.strip().lower() == "q":
            raw = raw.strip()
            if not _QVALUE.fullmatch(raw):
                return None
            q = float(raw)
    return MediaRange(type_, subtype, q)


def quality(ranges: Sequence[MediaRange], type_: str, subtype: str) -> float:
    """The highest quality among the most specific ranges that match, or 0.0."""
    for wanted in ((type_, subtype), (type_, "*"), ("*", "*")):
        matches = [r.q for r in ranges if (r.type, r.subtype) == wanted]
        if matches:
            return max(matches)
    return 0.0


def prefers_html(values: Sequence[str]) -> bool:
    """True only when `text/html` has a strictly higher quality than `application/json`."""
    ranges = parse_accept(values)
    return quality(ranges, "text", "html") > quality(ranges, "application", "json")
