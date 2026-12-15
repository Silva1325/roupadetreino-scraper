import json
from datetime import UTC, datetime

from roupadetreino.http import BlockedError, FetchError
from roupadetreino.models import FetchResult
from roupadetreino.orchestrator import collection_day, run_collection
from tests.conftest import make_product


class StubScraper:
    """Returns its whole catalogue at once (no streaming), as the Shopify (Alo)
    scraper does; the orchestrator saves the returned products."""
    def __init__(self, source, products=None, error=None):
        self.source = source
        self.products = products or []
        self.error = error

    def fetch(self, client, emit=None):
        if self.error:
            raise self.error
        return FetchResult(products=self.products, skipped=["bad one"])


class StreamingScraper:
    """Emits each product as a browser scraper does, then finishes or raises
    (after emitting what it had, as a mid-run block would)."""
    def __init__(self, source, products=None, error=None):
        self.source = source
        self.products = products or []
        self.error = error

    def fetch(self, client, emit=None):
        for product in self.products:
            emit(product)
        if self.error:
            raise self.error
        return FetchResult(products=[], skipped=["bad one"])


def run(conn, scrapers, day="2026-12-12"):
    return run_collection(conn, scrapers, client=None, day=day, now=lambda: "2026-12-12T06:00:00+00:00")


def test_one_failing_source_does_not_stop_the_others(conn):
    result = run(conn, [
        StubScraper("a", [make_product("p1", source="a")]),
        StubScraper("b", error=BlockedError("403")),
        StubScraper("c", error=RuntimeError("bug")),
        StubScraper("d", [make_product("p2", source="d")]),
    ])
    assert result.status == "partial"
    assert result.details["a"]["status"] == "ok" and result.details["a"]["skipped"] == 1
    assert result.details["b"]["status"] == "blocked"
    assert result.details["c"]["status"] == "failed" and "RuntimeError" in result.details["c"]["error"]
    assert conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 2

    row = conn.execute("SELECT status, finished_at, details FROM runs WHERE id = ?", (result.run_id,)).fetchone()
    assert row["status"] == "partial" and row["finished_at"]
    assert json.loads(row["details"])["b"]["error"] == "403"


def test_all_ok_and_all_failed(conn):
    assert run(conn, [StubScraper("a", [make_product(source="a")])]).status == "ok"
    assert run(conn, [StubScraper("a", error=FetchError("x"))]).status == "failed"


def test_empty_catalogue_is_a_failure_and_deactivates_nothing(conn):
    run(conn, [StubScraper("a", [make_product("p1", source="a")])], day="2026-12-12")
    result = run(conn, [StubScraper("a", [])], day="2026-12-13")
    assert result.details["a"]["status"] == "failed"
    assert conn.execute("SELECT is_active FROM products").fetchone()[0] == 1


def test_filter_drops_products_and_they_become_inactive(conn):
    from roupadetreino.classify import ProductFilter
    p_ok = make_product("ok", source="a")
    p_bag = make_product("bag", source="a")
    bag = p_bag.__class__(**{**p_bag.__dict__, "category": "Accessories:Luxury:Bag"})

    run(conn, [StubScraper("a", [p_ok, bag])], day="2026-12-12")          # no filter yet: both saved
    flt = {"a": ProductFilter(exclude_categories=("Accessories:Luxury",))}
    result = run_collection(conn, [StubScraper("a", [p_ok, bag])], client=None, day="2026-12-13",
                            now=lambda: "t", filters=flt)

    assert result.details["a"]["filtered"] == 1
    assert result.details["a"]["products"] == 1
    assert result.details["a"]["deactivated"] == 1
    active = dict(conn.execute("SELECT external_id, is_active FROM products").fetchall())
    assert active == {"ok": 1, "bag": 0}


def test_everything_filtered_out_is_a_failure(conn):
    from roupadetreino.classify import ProductFilter
    run(conn, [StubScraper("a", [make_product("p1", source="a")])], day="2026-12-12")
    result = run_collection(conn, [StubScraper("a", [make_product("p1", source="a")])], client=None,
                            day="2026-12-13", now=lambda: "t",
                            filters={"a": ProductFilter(include_categories=("Nothing",))})
    assert result.details["a"]["status"] == "failed"
    assert conn.execute("SELECT is_active FROM products").fetchone()[0] == 1   # nothing deactivated


def test_collection_day_uses_lisbon_time():
    # 23:30 UTC on 31 July is 00:30 on 1 August in Lisbon (summer time).
    assert collection_day("Europe/Lisbon", datetime(2026, 7, 31, 23, 30, tzinfo=UTC)) == "2026-08-01"
    assert collection_day("Europe/Lisbon", datetime(2026, 12, 31, 23, 30, tzinfo=UTC)) == "2026-12-31"


def test_interrupted_run_is_recorded_as_failed(conn):
    import pytest
    with pytest.raises(KeyboardInterrupt):
        run(conn, [StubScraper("a", error=KeyboardInterrupt())])
    status, details = conn.execute("SELECT status, details FROM runs").fetchone()
    assert status == "failed" and "interrupted" in details


def test_sources_are_fetched_at_the_same_time_and_saved_from_the_main_thread(conn):
    import threading
    barrier = threading.Barrier(3, timeout=5)   # fails unless all three fetch at once
    fetch_threads = set()

    class ConcurrentScraper(StubScraper):
        def fetch(self, client, emit=None):
            fetch_threads.add(threading.current_thread().name)
            barrier.wait()
            return super().fetch(client, emit)

    scrapers = [ConcurrentScraper(s, [make_product(f"p-{s}", source=s)]) for s in "abc"]
    result = run_collection(conn, scrapers, client=None, day="2026-12-12", now=lambda: "t", max_workers=3)

    assert result.status == "ok"
    assert len(fetch_threads) == 3 and threading.current_thread().name not in fetch_threads
    assert conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 3


def test_one_worker_runs_sources_one_after_another(conn):
    import threading
    running = []
    overlap = []

    class SerialScraper(StubScraper):
        def fetch(self, client, emit=None):
            overlap.append(len(running))
            running.append(self.source)
            threading.Event().wait(0.01)
            running.remove(self.source)
            return super().fetch(client, emit)

    scrapers = [SerialScraper(s, [make_product(f"p-{s}", source=s)]) for s in "abc"]
    assert run_collection(conn, scrapers, client=None, day="2026-12-12", now=lambda: "t",
                          max_workers=1).status == "ok"
    assert overlap == [0, 0, 0]


def test_each_store_gets_its_own_pause(conn):
    class FakeClient:
        def __init__(self, pace=None):
            self.pace = pace or {}
            self.forks = []

        def fork(self, **pace):
            child = FakeClient(pace)
            self.forks.append(child)
            return child

        def cancel(self):
            pass

    seen = {}

    class PaceScraper(StubScraper):
        def fetch(self, client, emit=None):
            seen[self.source] = client.pace
            return super().fetch(client, emit)

    root = FakeClient()
    scrapers = [PaceScraper(s, [make_product(f"p-{s}", source=s)]) for s in "ab"]
    paces = {"a": {"min_delay_seconds": 2.0, "jitter_seconds": 1.0}}
    for workers in (1, 2):
        seen.clear()
        run_collection(conn, scrapers, client=root, day="2026-12-12", now=lambda: "t",
                       max_workers=workers, paces=paces)
        assert seen["a"] == paces["a"]
        assert seen["b"] == {}


def test_a_blocked_store_keeps_what_it_already_collected(conn):
    ps = [make_product(f"p{i}", source="a") for i in range(3)]
    result = run(conn, [StreamingScraper("a", ps, error=BlockedError("429 rate limited"))])
    assert result.status == "partial"
    d = result.details["a"]
    assert d["status"] == "partial" and d["products"] == 3 and "429" in d["error"]
    assert conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 3     # saved before the block


def test_a_cut_short_store_does_not_deactivate_what_it_never_reached(conn):
    full = [make_product(x, source="a") for x in ("a", "b", "c")]
    run(conn, [StubScraper("a", full)], day="2026-12-12")              # all three saved, active
    reached = [make_product(x, source="a") for x in ("a", "b")]       # next day it blocks after two
    result = run(conn, [StreamingScraper("a", reached, error=BlockedError("429"))], day="2026-12-13")
    assert result.details["a"]["status"] == "partial"
    active = dict(conn.execute("SELECT external_id, is_active FROM products").fetchall())
    assert active == {"a": 1, "b": 1, "c": 1}        # nothing deactivated — 'c' was never reached


def test_streamed_products_are_written_in_batches_from_the_main_thread(conn, monkeypatch):
    import threading

    from roupadetreino import orchestrator
    monkeypatch.setattr(orchestrator, "SAVE_BATCH", 2)
    calls = []
    real = orchestrator.save_products

    def spy(conn, run_id, day, products):
        calls.append((len(products), threading.current_thread().name))
        return real(conn, run_id, day, products)

    monkeypatch.setattr(orchestrator, "save_products", spy)

    ps = [make_product(f"p{i}", source="a") for i in range(5)]
    result = run(conn, [StreamingScraper("a", ps)])

    assert result.details["a"]["products"] == 5
    assert [n for n, _ in calls] == [2, 2, 1]        # written as it goes, not all at the end
    assert all(name == threading.current_thread().name for _, name in calls)   # main thread only
