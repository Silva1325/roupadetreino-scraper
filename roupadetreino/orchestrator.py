"""Runs the scrapers for one day and records what happened.

Each source is isolated: if one store fails, the others still run, and the
failure is written to the `runs` table instead of being hidden.

Stores are scraped at the same time, one thread each (up to `max_workers`),
each with its own forked client: every site still gets one request at a time
with the same pause, but a slow store no longer makes the others wait. Only the
fetching is parallel; the database is written from this thread alone.

A store is saved as it goes, not all at once at the end: each scraper hands its
products to a sink that puts them on a queue, and this thread drains the queue
and writes them in small batches. So a store that is blocked or crashes
part-way keeps whatever it had already collected (its status becomes 'partial').
Only a store that finishes has its unseen products marked inactive — a store cut
short never reached the rest of its catalogue, so it must not deactivate it.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from queue import Queue
from zoneinfo import ZoneInfo

from .classify import ProductFilter
from .db import mark_missing_inactive, save_products
from .http import BlockedError, FetchError, PoliteClient
from .models import ScrapedProduct
from .sources import Scraper

log = logging.getLogger(__name__)

SAVE_BATCH = 50          # products written per transaction while a store streams


@dataclass(frozen=True)
class RunResult:
    run_id: int
    day: str
    status: str                  # 'ok', 'partial' or 'failed'
    details: dict[str, dict]


@dataclass
class _Store:
    """Running totals for one source as its products are written."""
    products: int = 0            # saved, after the filter
    variants: int = 0
    images: int = 0
    filtered: int = 0            # dropped by the filter
    raw: int = 0                 # seen, before the filter
    buffer: list[ScrapedProduct] = field(default_factory=list)


def collection_day(timezone: str, now: datetime | None = None) -> str:
    """The collection day (YYYY-MM-DD) in the configured timezone."""
    now = now or datetime.now(UTC)
    return now.astimezone(ZoneInfo(timezone)).date().isoformat()


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def run_collection(
    conn: sqlite3.Connection,
    scrapers: list[Scraper],
    client: PoliteClient,
    day: str,
    now: Callable[[], str] = utc_now,
    filters: dict[str, ProductFilter] | None = None,
    max_workers: int | None = None,
    paces: dict[str, dict[str, float]] | None = None,
) -> RunResult:
    """`paces`: a store's own pause between requests ({source: {"min_delay_seconds": .., "jitter_seconds": ..}}),
    in place of the client's."""
    filters = filters or {}
    paces = paces or {}
    with conn:
        run_id = conn.execute(
            "INSERT INTO runs (run_date, started_at, status) VALUES (?, ?, 'running')",
            (day, now()),
        ).lastrowid

    details: dict[str, dict] = {}
    try:
        status = _collect(conn, scrapers, client, day, run_id, filters, details, max_workers, paces)
    except BaseException:
        # Ctrl+C or an unexpected crash: record it instead of leaving the run "running".
        details["_interrupted"] = {"status": "failed", "error": "run interrupted"}
        _finish(conn, run_id, now(), "failed", details)
        raise
    _finish(conn, run_id, now(), status, details)
    return RunResult(run_id=run_id, day=day, status=status, details=details)


def _finish(conn: sqlite3.Connection, run_id: int, finished_at: str, status: str, details: dict) -> None:
    with conn:
        conn.execute(
            "UPDATE runs SET finished_at = ?, status = ?, details = ? WHERE id = ?",
            (finished_at, status, json.dumps(details, sort_keys=True), run_id),
        )


def _collect(
    conn: sqlite3.Connection,
    scrapers: list[Scraper],
    client: PoliteClient,
    day: str,
    run_id: int,
    filters: dict[str, ProductFilter],
    details: dict[str, dict],
    max_workers: int | None = None,
    paces: dict[str, dict[str, float]] | None = None,
) -> str:
    """Run every scraper, writing products as they arrive and filling `details`;
    returns the run status."""
    paces = paces or {}
    workers = max(1, min(len(scrapers), max_workers or len(scrapers)))
    queue: Queue = Queue()
    stores = {scraper.source: _Store() for scraper in scrapers}
    by_source = {scraper.source: scraper for scraper in scrapers}

    def work(scraper: Scraper, forked: PoliteClient | None) -> None:
        source = scraper.source
        log.info("%s: collecting", source)
        emit = lambda product: queue.put(("product", source, product))  # noqa: E731
        try:
            result = scraper.fetch(forked, emit)
        except BlockedError as exc:
            queue.put(("blocked", source, exc))
        except FetchError as exc:
            queue.put(("failed", source, exc))
        except Exception as exc:
            log.exception("%s: unexpected scraper error", source)
            queue.put(("crashed", source, exc))
        except BaseException as exc:                 # Ctrl+C / SystemExit inside a worker
            queue.put(("fatal", source, exc))
        else:
            queue.put(("done", source, result))

    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="scraper")
    try:
        for scraper in scrapers:
            pool.submit(work, scraper, _client_for(client, workers, paces.get(scraper.source)))
        pending = set(stores)
        while pending:
            kind, source, payload = queue.get()
            if kind == "product":
                _buffer(conn, run_id, day, source, stores[source], payload, filters)
            elif kind == "fatal":
                raise payload                        # re-raise on this thread, as before
            else:
                _finalize(conn, run_id, day, source, stores[source], kind, payload, filters, details)
                pending.discard(source)
    except BaseException:
        # Ctrl+C or a crash: stop the other stores at their next request instead
        # of letting them run on for hours in the background.
        if client is not None:
            client.cancel()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    pool.shutdown(wait=True)

    statuses = [d["status"] for d in details.values()]
    if scrapers and all(s == "ok" for s in statuses):
        return "ok"
    if any(s in ("ok", "partial") for s in statuses):   # some data saved
        return "partial"
    return "failed"


def _client_for(client: PoliteClient | None, workers: int,
                pace: dict[str, float] | None = None) -> PoliteClient | None:
    """Each thread gets its own client (requests.Session is not thread-safe),
    with the store's own pause if it has one."""
    if client is None or (workers == 1 and not pace):
        return client
    return client.fork(**(pace or {}))


def _buffer(conn: sqlite3.Connection, run_id: int, day: str, source: str,
            store: _Store, product: ScrapedProduct, filters: dict[str, ProductFilter]) -> None:
    store.buffer.append(product)
    if len(store.buffer) >= SAVE_BATCH:
        _flush(conn, run_id, day, source, store, filters)


def _flush(conn: sqlite3.Connection, run_id: int, day: str, source: str,
           store: _Store, filters: dict[str, ProductFilter]) -> None:
    """Filter and write the buffered products, one transaction. Products that
    are already saved stay saved even if the store is cut short after this."""
    batch, store.buffer = store.buffer, []
    if not batch:
        return
    store.raw += len(batch)
    kept, dropped = filters.get(source, ProductFilter()).apply(batch)
    store.filtered += dropped
    if kept:
        stats = save_products(conn, run_id, day, kept)
        store.products += stats.products
        store.variants += stats.variants
        store.images += stats.images


def _finalize(
    conn: sqlite3.Connection,
    run_id: int,
    day: str,
    source: str,
    store: _Store,
    kind: str,
    payload: object,
    filters: dict[str, ProductFilter],
    details: dict[str, dict],
) -> None:
    """Record one finished store, after writing whatever it still had buffered."""
    skipped = 0
    if kind == "done":
        store.buffer.extend(payload.products)   # products a non-streaming scraper returned
        skipped = len(payload.skipped)
    _flush(conn, run_id, day, source, store, filters)   # keep what was collected, even on error

    if kind != "done":
        error = f"{type(payload).__name__}: {payload}" if kind == "crashed" else str(payload)
        if store.products:
            # Saved something, then stopped: keep it, but do not deactivate the
            # rest (we never reached it).
            log.error("%s: %s after saving %d products (kept)", source, kind, store.products)
            details[source] = {"status": "partial", "error": error, "products": store.products,
                               "variants": store.variants, "images": store.images, "filtered": store.filtered}
        else:
            status = "blocked" if kind == "blocked" else "failed"
            log.error("%s: %s: %s", source, status, error)
            details[source] = {"status": status, "error": error}
        return

    if store.raw == 0:
        # An empty catalogue almost always means the site changed, not that
        # every product vanished; don't deactivate everything.
        log.error("%s: no products returned", source)
        details[source] = {"status": "failed", "error": "no products returned", "skipped": skipped}
        return
    if store.products == 0:
        # Everything filtered out points to a wrong filter, not an empty store.
        log.error("%s: all %d products were filtered out; check the filter in config", source, store.filtered)
        details[source] = {"status": "failed", "error": "all products filtered out", "filtered": store.filtered}
        return

    deactivated = mark_missing_inactive(conn, source, day)
    details[source] = {
        "status": "ok",
        "products": store.products,
        "variants": store.variants,
        "images": store.images,
        "skipped": skipped,
        "filtered": store.filtered,
        "deactivated": deactivated,
    }
    log.info("%s: %d products, %d variants, %d filtered out, %d skipped",
             source, store.products, store.variants, store.filtered, skipped)
