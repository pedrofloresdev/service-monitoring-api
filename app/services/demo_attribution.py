"""Which client created which visitor service (spec 003b RF-9 to RF-11).

In memory only, lost on restart. Checking the per-client cap and recording an attribution are
serialized by the cap step (`service_writes.cap_guard`); this store's own lock only keeps its
data structures consistent.
"""

from __future__ import annotations

import threading
from collections import Counter


class Attribution:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owner: dict[int, str] = {}
        self._counts: Counter[str] = Counter()

    def count(self, client: str) -> int:
        with self._lock:
            return self._counts[client]

    def owners(self) -> dict[int, str]:
        with self._lock:
            return dict(self._owner)

    def record(self, service_id: int, client: str) -> None:
        with self._lock:
            self._forget(service_id)
            self._owner[service_id] = client
            self._counts[client] += 1

    def remove(self, service_id: int) -> None:
        with self._lock:
            self._forget(service_id)

    def clear(self) -> None:
        """A committed reset removed every visitor service (003c RF-5)."""
        with self._lock:
            self._owner.clear()
            self._counts.clear()

    def _forget(self, service_id: int) -> None:
        client = self._owner.pop(service_id, None)
        if client is not None:
            self._counts[client] -= 1
            if self._counts[client] <= 0:
                del self._counts[client]


# Set at startup while demo mode is on; None means no per-client cap (RF-14).
attribution: Attribution | None = None
