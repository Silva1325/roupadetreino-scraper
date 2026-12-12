"""Daily seals: tamper-evident record of each day's collected data.

For a day D:
1. the day's observations (with product, variant and image data as seen
   that day) are serialized canonically: fixed order, sorted keys, fixed
   separators, prices as integer cents -> the same data always gives the
   same bytes;
2. those bytes are written to snapshots/D.vN.jsonl.gz (gzip without a
   timestamp, so the file is reproducible too);
3. sha256 = SHA-256("roupadetreino-seal-v1" + previous seal's hash + bytes),
   which chains every seal to the one before it;
4. a small .seal text file with the hash is written; that is the file
   OpenTimestamps stamps (see anchor.py).

A re-run of an already sealed day adds version N+1 if the data changed (identical
data keeps the existing seal); a seal is never overwritten.
Verification checks the snapshot file against the hash and the chain, and
the database's observations against the snapshot.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from opentimestamps.core.serialize import StreamDeserializationContext
from opentimestamps.core.timestamp import DetachedTimestampFile

SEAL_FORMAT = "roupadetreino-seal-v1"


@dataclass(frozen=True)
class Seal:
    date: str
    version: int
    row_count: int
    sha256: str
    prev_sha256: str | None
    snapshot_path: Path
    seal_path: Path


def build_snapshot(conn: sqlite3.Connection, day: str) -> list[dict[str, Any]]:
    """One record per product observed on `day`, variants and images nested."""
    rows = conn.execute(
        """
        SELECT p.id AS pid, p.source, p.external_id AS product_id, p.name, p.url, p.category, p.gender,
               v.external_id AS variant_id, v.size, v.colour,
               o.price_cents, o.compare_at_cents, o.currency, o.in_stock
        FROM price_observations o
        JOIN variants v ON v.id = o.variant_id
        JOIN products p ON p.id = v.product_id
        WHERE o.date = ?
        ORDER BY p.source, p.external_id, v.external_id
        """,
        (day,),
    ).fetchall()

    images: dict[int, list[dict[str, Any]]] = {}
    for img in conn.execute(
        "SELECT product_id, url, position, colour FROM product_images "
        "WHERE last_seen = ? ORDER BY product_id, position, url",
        (day,),
    ):
        images.setdefault(img["product_id"], []).append(
            {"url": img["url"], "position": img["position"], "colour": img["colour"]}
        )

    records: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    current_pid: int | None = None
    for r in rows:
        if r["pid"] != current_pid:
            current_pid = r["pid"]
            current = {
                "source": r["source"],
                "product_id": r["product_id"],
                "name": r["name"],
                "url": r["url"],
                "category": r["category"],
                "gender": r["gender"],
                "images": images.get(r["pid"], []),
                "variants": [],
            }
            records.append(current)
        assert current is not None
        current["variants"].append({
            "variant_id": r["variant_id"],
            "size": r["size"],
            "colour": r["colour"],
            "price_cents": r["price_cents"],
            "compare_at_cents": r["compare_at_cents"],
            "currency": r["currency"],
            "in_stock": bool(r["in_stock"]),
        })
    return records


def serialize(records: list[dict[str, Any]]) -> bytes:
    lines = [json.dumps(r, sort_keys=True, separators=(",", ":"), ensure_ascii=False) for r in records]
    return ("\n".join(lines) + "\n").encode("utf-8") if lines else b""


def compute_hash(prev_sha256: str | None, body: bytes) -> str:
    h = hashlib.sha256()
    h.update(f"{SEAL_FORMAT}\nprev:{prev_sha256 or ''}\n".encode("ascii"))
    h.update(body)
    return h.hexdigest()


def seal_day(conn: sqlite3.Connection, day: str, snapshots_dir: Path, created_at: str) -> Seal | None:
    records = build_snapshot(conn, day)
    if not records:
        return None
    body = serialize(records)
    row_count = sum(len(r["variants"]) for r in records)

    prev = conn.execute("SELECT * FROM daily_seals ORDER BY rowid DESC LIMIT 1").fetchone()
    if prev is not None and prev["date"] == day and compute_hash(prev["prev_sha256"], body) == prev["sha256"]:
        return None   # same data as this day's latest seal: nothing new to seal
    prev_sha256 = prev["sha256"] if prev else None
    version = conn.execute(
        "SELECT COALESCE(MAX(version), 0) + 1 FROM daily_seals WHERE date = ?", (day,)
    ).fetchone()[0]
    sha256 = compute_hash(prev_sha256, body)

    snapshots_dir.mkdir(parents=True, exist_ok=True)
    snapshot_path = snapshots_dir / f"{day}.v{version}.jsonl.gz"
    seal_path = snapshots_dir / f"{day}.v{version}.seal"
    _write_new(snapshot_path, _gzip(body))
    _write_new(seal_path, seal_text(day, version, row_count, sha256, prev_sha256).encode("ascii"))

    with conn:
        conn.execute(
            """
            INSERT INTO daily_seals (date, version, row_count, sha256, prev_sha256,
                                     snapshot_path, seal_path, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (day, version, row_count, sha256, prev_sha256,
             str(snapshot_path), str(seal_path), created_at),
        )
    return Seal(day, version, row_count, sha256, prev_sha256, snapshot_path, seal_path)


def seal_text(day: str, version: int, row_count: int, sha256: str, prev_sha256: str | None) -> str:
    return (
        f"{SEAL_FORMAT}\n"
        f"date={day}\n"
        f"version={version}\n"
        f"rows={row_count}\n"
        f"sha256={sha256}\n"
        f"prev_sha256={prev_sha256 or ''}\n"
    )


def verify_seals(conn: sqlite3.Connection, day: str | None = None) -> list[str]:
    """Check seals (all, or one day's). Returns a list of problems; empty means OK."""
    seals = conn.execute("SELECT rowid, * FROM daily_seals ORDER BY rowid").fetchall()
    problems: list[str] = []
    previous_sha: str | None = None
    latest_version: dict[str, int] = {}
    for s in seals:
        latest_version[s["date"]] = max(latest_version.get(s["date"], 0), s["version"])

    for s in seals:
        label = f"{s['date']} v{s['version']}"
        if s["prev_sha256"] != previous_sha:
            problems.append(f"{label}: chain broken (previous hash does not match)")
        previous_sha = s["sha256"]
        if day is not None and s["date"] != day:
            continue

        snapshot = Path(s["snapshot_path"])
        try:
            body = gzip.decompress(snapshot.read_bytes())
        except (OSError, EOFError, gzip.BadGzipFile) as exc:
            problems.append(f"{label}: cannot read snapshot {snapshot}: {exc}")
            continue
        if compute_hash(s["prev_sha256"], body) != s["sha256"]:
            problems.append(f"{label}: snapshot does not match its hash (altered?)")
            continue

        records = [json.loads(line) for line in body.decode("utf-8").splitlines()]
        if sum(len(r["variants"]) for r in records) != s["row_count"]:
            problems.append(f"{label}: row count does not match")

        seal_file = Path(s["seal_path"])
        expected = seal_text(s["date"], s["version"], s["row_count"], s["sha256"], s["prev_sha256"])
        try:
            if seal_file.read_text(encoding="ascii") != expected:
                problems.append(f"{label}: seal file content does not match the database")
        except OSError as exc:
            problems.append(f"{label}: cannot read seal file {seal_file}: {exc}")

        proof = s["anchor_proof"]
        if proof and not proof_matches(Path(proof), seal_file):
            problems.append(f"{label}: OpenTimestamps proof {proof} missing or not for this seal file")

        # The database's prices for that day must still match the latest seal.
        # (Names/URLs may legitimately change later, so only prices and stock are compared.)
        if s["version"] == latest_version[s["date"]]:
            if _observations(records) != _observations(build_snapshot(conn, s["date"])):
                problems.append(f"{label}: database prices differ from the sealed snapshot")

    # Prices for a day that was never sealed cannot be proven (or were added afterwards).
    sealed_days = set(latest_version)
    for (unsealed,) in conn.execute("SELECT DISTINCT date FROM price_observations ORDER BY date"):
        if unsealed not in sealed_days and (day is None or unsealed == day):
            problems.append(f"{unsealed}: prices in the database but no seal for that day")
    return problems


def proof_matches(proof: Path, seal_file: Path) -> bool:
    """True if `proof` is an OpenTimestamps proof for exactly this seal file."""
    try:
        with open(proof, "rb") as fd:
            detached = DetachedTimestampFile.deserialize(StreamDeserializationContext(fd))
        return detached.file_digest == hashlib.sha256(seal_file.read_bytes()).digest()
    except Exception:   # unreadable or not a proof file
        return False


def _observations(records: list[dict[str, Any]]) -> set[tuple]:
    return {
        (r["source"], r["product_id"], v["variant_id"], v["price_cents"],
         v["compare_at_cents"], v["currency"], bool(v["in_stock"]))
        for r in records for v in r["variants"]
    }


def _gzip(body: bytes) -> bytes:
    return gzip.compress(body, compresslevel=9, mtime=0)


def _write_new(path: Path, data: bytes) -> None:
    """Write atomically and never overwrite an existing file."""
    if path.exists():
        raise FileExistsError(f"refusing to overwrite {path}")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
