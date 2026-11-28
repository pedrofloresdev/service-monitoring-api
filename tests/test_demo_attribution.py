"""Visitor-service attribution to clients (spec 003b RF-9, RF-10, RF-11)."""

import threading

from app.services.demo_attribution import Attribution

A, B = "203.0.113.1", "203.0.113.2"


class TestAttributionStore:
    def test_record_and_count(self) -> None:
        store = Attribution()
        store.record(1, A)
        store.record(2, A)
        store.record(3, B)
        assert (store.count(A), store.count(B), store.count("unknown")) == (2, 1, 0)

    def test_remove(self) -> None:
        store = Attribution()
        store.record(1, A)
        store.record(2, A)
        store.remove(1)
        assert store.count(A) == 1
        store.remove(2)
        assert store.count(A) == 0 and store.owners() == {}

    def test_removing_an_unattributed_service_is_harmless(self) -> None:
        store = Attribution()
        store.record(1, A)
        store.remove(999)  # e.g. a visitor service created before a restart
        assert store.count(A) == 1

    def test_clear(self) -> None:
        store = Attribution()
        store.record(1, A)
        store.record(2, B)
        store.clear()
        assert store.count(A) == store.count(B) == 0 and store.owners() == {}

    def test_recording_an_id_again_moves_it(self) -> None:
        store = Attribution()
        store.record(1, A)
        store.record(1, B)  # ids are never reused on PostgreSQL; kept consistent anyway
        assert (store.count(A), store.count(B)) == (0, 1)

    def test_concurrent_record_and_remove_keep_exact_counts(self) -> None:
        store = Attribution()
        start = threading.Barrier(8)

        def work(offset: int) -> None:
            start.wait()
            for i in range(500):
                store.record(offset * 1000 + i, A)
            for i in range(0, 500, 2):
                store.remove(offset * 1000 + i)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert store.count(A) == 8 * 250 and len(store.owners()) == 8 * 250
