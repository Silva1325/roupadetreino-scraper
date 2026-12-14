"""Runs the scrapers for one day and records what happened.

Each source is isolated: if one store fails, the others still run, and the
failure is written to the `runs` table instead of being hidden.

Stores are scraped at the same time, one thread each (up to `max_workers`),
each with its own forked client: every site still gets one request at a time
with the same pause, but a slow store no longer makes the others wait. Only
the fetching is parallel; the database is written from this thread alone, one
store at a time, as each finishes.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from .classify import ProductFilter
from .db import mark_missing_inactive, save_products
from .http import BlockedError, FetchError, PoliteClient
from .models import FetchResult
from .sources import Scraper

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunResult:
    run_id: int
    day: str
    status: str                  # 'ok', 'partial' or 'failed'
    details: dict[str, dict]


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
    """Run every scraper, filling `details`; returns the run status."""
    workers = max(1, min(len(scrapers), max_workers or len(scrapers)))
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="scraper")
    try:
        futures = {pool.submit(_fetch, scraper, _client_for(client, workers, (paces or {}).get(scraper.source))): scraper
                   for scraper in scrapers}
        for future in as_completed(futures):
            _store(conn, futures[future], future, day, run_id, filters, details)
    except BaseException:
        # Ctrl+C or a crash: stop the other stores at their next request instead
        # of letting them run on for hours in the background.
        if client is not None:
            client.cancel()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    pool.shutdown(wait=True)

    ok = sum(1 for d in details.values() if d["status"] == "ok")
    if scrapers and ok == len(scrapers):
        return "ok"
    return "failed" if ok == 0 else "partial"


def _client_for(client: PoliteClient | None, workers: int,
                pace: dict[str, float] | None = None) -> PoliteClient | None:
    """Each thread gets its own client (requests.Session is not thread-safe),
    with the store's own pause if it has one."""
    if client is None or (workers == 1 and not pace):
        return client
    return client.fork(**(pace or {}))


def _fetch(scraper: Scraper, client: PoliteClient | None) -> FetchResult:
    log.info("%s: collecting", scraper.source)
    return scraper.fetch(client)


def _store(
    conn: sqlite3.Connection,
    scraper: Scraper,
    future: Future,
    day: str,
    run_id: int,
    filters: dict[str, ProductFilter],
    details: dict[str, dict],
) -> None:
    """Record one finished scraper: save its products, or why it failed."""
    source = scraper.source
    try:
        result = future.result()
    except BlockedError as exc:
        log.error("%s: blocked: %s", source, exc)
        details[source] = {"status": "blocked", "error": str(exc)}
        return
    except FetchError as exc:
        log.error("%s: fetch failed: %s", source, exc)
        details[source] = {"status": "failed", "error": str(exc)}
        return
    except Exception as exc:  # isolate one broken scraper from the rest, but log it fully
        log.exception("%s: unexpected scraper error", source)
        details[source] = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
        return

    if not result.products:
        # An empty catalogue almost always means the site changed, not that
        # every product vanished; don't deactivate everything.
        log.error("%s: no products returned", source)
        details[source] = {"status": "failed", "error": "no products returned",
                           "skipped": len(result.skipped)}
        return

    products, filtered = filters.get(source, ProductFilter()).apply(result.products)
    if not products:
        # Everything filtered out points to a wrong filter, not an empty store.
        log.error("%s: all %d products were filtered out; check the filter in config", source, filtered)
        details[source] = {"status": "failed", "error": "all products filtered out",
                           "filtered": filtered}
        return

    try:
        stats = save_products(conn, run_id, day, products)
        deactivated = mark_missing_inactive(conn, source, day)
    except sqlite3.Error as exc:
        log.exception("%s: database error, nothing saved for this source", source)
        details[source] = {"status": "failed", "error": f"database: {exc}"}
        return

    details[source] = {
        "status": "ok",
        "products": stats.products,
        "variants": stats.variants,
        "images": stats.images,
        "skipped": len(result.skipped),
        "filtered": filtered,
        "deactivated": deactivated,
    }
    log.info("%s: %d products, %d variants, %d filtered out, %d skipped",
             source, stats.products, stats.variants, filtered, len(result.skipped))
