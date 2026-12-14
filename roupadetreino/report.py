"""A human-readable health report for one day's collection.

The scraper records what happened in machine form only: the `runs` table holds
a per-source JSON blob, and the prices land in the database. This turns that
into a Markdown page a person opens once a day to answer one question: did this
day's collection run cleanly and is it safe to trust?

It is a view over data that lives elsewhere, never the source of truth: the
sealed snapshot is. Reports are regenerable and disposable, so they are written
under data/ (git-ignored) and can be rebuilt from the database at any time.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

# Per-source numbers for the day, from the prices actually saved.
_PER_SOURCE = """
SELECT p.source AS source,
       COUNT(*) AS observations,
       COALESCE(SUM(po.in_stock), 0) AS in_stock,
       MIN(po.price_cents) AS lo,
       MAX(po.price_cents) AS hi,
       AVG(po.price_cents) AS avg,
       SUM(CASE WHEN po.compare_at_cents > po.price_cents THEN 1 ELSE 0 END) AS on_sale
FROM price_observations po
JOIN variants v ON v.id = po.variant_id
JOIN products p ON p.id = v.product_id
WHERE po.date = ?
GROUP BY p.source
"""


def write_report(conn: sqlite3.Connection, day: str, reports_dir: str | Path) -> Path:
    """Build the report for `day` and write it to reports_dir/<day>.md."""
    reports_dir = Path(reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)
    path = reports_dir / f"{day}.md"
    path.write_text(build_report(conn, day), encoding="utf-8")
    return path


def build_report(conn: sqlite3.Connection, day: str) -> str:
    run = conn.execute(
        "SELECT id, started_at, finished_at, status, details FROM runs "
        "WHERE run_date = ? ORDER BY id DESC LIMIT 1",
        (day,),
    ).fetchone()

    out: list[str] = [f"# Collection report — {day}", ""]
    if run is None:
        out.append("No collection run was recorded for this day.")
        return "\n".join(out) + "\n"

    details = _load_details(run["details"])
    stores = {k: v for k, v in details.items() if not k.startswith("_")}
    stats = {r["source"]: r for r in conn.execute(_PER_SOURCE, (day,))}

    out.append(f"- **Run:** #{run['id']} · status **{run['status']}**")
    out.append(f"- **Started:** {run['started_at'] or '—'}  ·  "
               f"**Finished:** {run['finished_at'] or '— (did not finish)'}"
               f"{_duration(run['started_at'], run['finished_at'])}")
    out.append(f"- **Stores:** {_counts(stores)}")
    out.append("")

    out.append("| Store | Status | Products | Variants | In stock | Price € (min / avg / max) | On sale | Skipped |")
    out.append("|---|---|--:|--:|--:|---|--:|--:|")
    for name in sorted(stores):
        out.append(_store_row(name, stores[name], stats.get(name)))
    out.append("")

    notes = _notes(stores)
    if notes:
        out.append("## Needs a look")
        out.extend(notes)
        out.append("")

    out.append("## Day total")
    out.append(_totals(conn, day))
    out.append("")
    out.append("## Integrity seal")
    out.append(_seal_line(conn, day))
    out.append("")
    return "\n".join(out) + "\n"


# -- pieces -----------------------------------------------------------------

def _store_row(name: str, detail: dict, stat: sqlite3.Row | None) -> str:
    status = detail.get("status", "?")
    if status != "ok" or stat is None:
        # Failed, blocked or nothing saved: no numbers to show, the note explains why.
        return f"| {name} | **{status}** | — | — | — | — | — | — |"
    obs = stat["observations"]
    stock = f"{stat['in_stock']}/{obs} ({_pct(stat['in_stock'], obs)})" if obs else "—"
    price = (f"{_eur(stat['lo'])} / {_eur(stat['avg'])} / {_eur(stat['hi'])}" if obs else "—")
    return (f"| {name} | {status} | {detail.get('products', 0)} | {detail.get('variants', 0)} "
            f"| {stock} | {price} | {stat['on_sale']} | {detail.get('skipped', 0)} |")


def _notes(stores: dict[str, dict]) -> list[str]:
    notes: list[str] = []
    for name in sorted(stores):
        d = stores[name]
        if d.get("status") != "ok":
            notes.append(f"- **{name}** — {d.get('status', '?')}: {d.get('error', 'no detail')}")
            continue
        extras = []
        if d.get("deactivated"):
            extras.append(f"{d['deactivated']} products no longer seen → marked inactive")
        if d.get("filtered"):
            extras.append(f"{d['filtered']} filtered out by config")
        if d.get("skipped"):
            extras.append(f"{d['skipped']} pages skipped (failures, gone or not for sale here)")
        if extras:
            notes.append(f"- **{name}** — " + "; ".join(extras))
    return notes


def _totals(conn: sqlite3.Connection, day: str) -> str:
    row = conn.execute(
        """SELECT COUNT(DISTINCT p.id) AS products, COUNT(*) AS observations,
                  COALESCE(SUM(po.in_stock), 0) AS in_stock
           FROM price_observations po
           JOIN variants v ON v.id = po.variant_id
           JOIN products p ON p.id = v.product_id
           WHERE po.date = ?""",
        (day,),
    ).fetchone()
    obs = row["observations"]
    return (f"**{row['products']}** products · **{obs}** price points · "
            f"**{_pct(row['in_stock'], obs)}** of variants in stock" if obs
            else "Nothing was saved for this day.")


def _seal_line(conn: sqlite3.Connection, day: str) -> str:
    seal = conn.execute(
        "SELECT version, row_count, sha256, anchored_at FROM daily_seals "
        "WHERE date = ? ORDER BY version DESC LIMIT 1",
        (day,),
    ).fetchone()
    if seal is None:
        return "Not sealed yet."
    anchored = f"anchored {seal['anchored_at']}" if seal["anchored_at"] else "**not anchored yet** (run `anchor`)"
    return (f"v{seal['version']} · {seal['row_count']} rows · "
            f"sha256 `{seal['sha256'][:12]}…` · {anchored}")


def _counts(stores: dict[str, dict]) -> str:
    kinds: dict[str, int] = {}
    for d in stores.values():
        kinds[d.get("status", "?")] = kinds.get(d.get("status", "?"), 0) + 1
    return ", ".join(f"{n} {status}" for status, n in sorted(kinds.items())) or "none"


def _load_details(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _duration(started: str | None, finished: str | None) -> str:
    if not started or not finished:
        return ""
    try:
        secs = (datetime.fromisoformat(finished) - datetime.fromisoformat(started)).total_seconds()
    except ValueError:
        return ""
    if secs < 0:
        return ""
    hours, rem = divmod(int(secs), 3600)
    minutes = rem // 60
    return f"  ·  took {hours}h{minutes:02d}" if hours else f"  ·  took {minutes} min"


def _eur(cents: float | int | None) -> str:
    return "—" if cents is None else f"{cents / 100:.2f}"


def _pct(part: int, whole: int) -> str:
    return "—" if not whole else f"{100 * part / whole:.0f}%"
