"""Runs the scrapers for one day and records what happened.

Each source is isolated: if one store fails, the others still run, and the
failure is written to the `runs` table instead of being hidden.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from .classify import ProductFilter
from .db import mark_missing_inactive, save_products
from .http import BlockedError, FetchError, PoliteClient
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
) -> RunResult:
    filters = filters or {}
    with conn:
        run_id = conn.execute(
            "INSERT INTO runs (run_date, started_at, status) VALUES (?, ?, 'running')",
            (day, now()),
        ).lastrowid

    details: dict[str, dict] = {}
    try:
        status = _collect(conn, scrapers, client, day, run_id, filters, details)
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
) -> str:
    """Run every scraper, filling `details`; returns the run status."""
    for scraper in scrapers:
        source = scraper.source
        log.info("%s: collecting", source)
        try:
            result = scraper.fetch(client)
        except BlockedError as exc:
            log.error("%s: blocked: %s", source, exc)
            details[source] = {"status": "blocked", "error": str(exc)}
            continue
        except FetchError as exc:
            log.error("%s: fetch failed: %s", source, exc)
            details[source] = {"status": "failed", "error": str(exc)}
            continue
        except Exception as exc:  # isolate one broken scraper from the rest, but log it fully
            log.exception("%s: unexpected scraper error", source)
            details[source] = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
            continue

        if not result.products:
            # An empty catalogue almost always means the site changed, not that
            # every product vanished; don't deactivate everything.
            log.error("%s: no products returned", source)
            details[source] = {"status": "failed", "error": "no products returned",
                               "skipped": len(result.skipped)}
            continue

        products, filtered = filters.get(source, ProductFilter()).apply(result.products)
        if not products:
            # Everything filtered out points to a wrong filter, not an empty store.
            log.error("%s: all %d products were filtered out; check the filter in config", source, filtered)
            details[source] = {"status": "failed", "error": "all products filtered out",
                               "filtered": filtered}
            continue

        try:
            stats = save_products(conn, run_id, day, products)
            deactivated = mark_missing_inactive(conn, source, day)
        except sqlite3.Error as exc:
            log.exception("%s: database error, nothing saved for this source", source)
            details[source] = {"status": "failed", "error": f"database: {exc}"}
            continue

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

    ok = sum(1 for d in details.values() if d["status"] == "ok")
    if scrapers and ok == len(scrapers):
        return "ok"
    return "failed" if ok == 0 else "partial"
