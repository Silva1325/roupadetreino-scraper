"""Anchor seal files with OpenTimestamps, so their date can be proven by a third party.

Does what `ots stamp` does, with the official `opentimestamps` library (the
`ots` command-line client does not start on Windows with Python 3.14):

1. SHA-256 of the seal file, plus a random nonce (so the proof reveals
   nothing about other files stamped together);
2. that digest goes to public calendar servers, which promise to put it in
   a Bitcoin transaction within a few hours; at least 2 must answer;
3. their answers are saved as a standard `<seal>.ots` proof next to the seal.

Only the digest leaves this machine, never the data. The proof is "pending"
until the Bitcoin block exists; it can be checked and completed with any
OpenTimestamps client (e.g. https://opentimestamps.org).
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from opentimestamps.calendar import RemoteCalendar
from opentimestamps.core.op import OpAppend, OpSHA256
from opentimestamps.core.serialize import StreamSerializationContext
from opentimestamps.core.timestamp import DetachedTimestampFile, Timestamp

from .seal import proof_matches

log = logging.getLogger(__name__)

# The same public calendars the official client uses by default.
CALENDARS = (
    "https://a.pool.opentimestamps.org",
    "https://b.pool.opentimestamps.org",
    "https://a.pool.eternitywall.com",
    "https://ots.btc.catallaxy.com",
)
MIN_CALENDARS = 2          # as the official client: the proof needs at least 2 answers
TIMEOUT_SECONDS = 10

Submit = Callable[[str, bytes], Timestamp]


def _submit(calendar_url: str, digest: bytes) -> Timestamp:
    calendar = RemoteCalendar(calendar_url, user_agent="roupadetreino-scraper")
    return calendar.submit(digest, timeout=TIMEOUT_SECONDS)


def stamp(seal_path: Path, submit: Submit = _submit) -> Path | None:
    """Write `<seal>.ots`. Returns its path, or None if it could not be made."""
    proof = seal_path.with_name(seal_path.name + ".ots")
    if proof.exists():
        if proof_matches(proof, seal_path):
            log.info("%s already exists and matches the seal; using it", proof.name)
            return proof
        log.error("%s already exists but is not a proof for this seal; not overwriting it", proof)
        return None
    try:
        data = seal_path.read_bytes()
    except OSError as exc:
        log.error("cannot read %s: %s", seal_path, exc)
        return None

    detached = DetachedTimestampFile(OpSHA256(), Timestamp(hashlib.sha256(data).digest()))
    nonced = detached.timestamp.ops.add(OpAppend(os.urandom(16)))
    tip = nonced.ops.add(OpSHA256())

    answered = []
    for url in CALENDARS:
        try:
            tip.merge(submit(url, tip.msg))
            answered.append(url)
        except Exception as exc:   # network errors, bad answers: try the next calendar
            log.warning("calendar %s did not answer: %s", url, exc)
    if len(answered) < MIN_CALENDARS:
        log.error("only %d calendar(s) answered for %s (need %d); not anchored",
                  len(answered), seal_path, MIN_CALENDARS)
        return None

    try:
        with open(proof, "xb") as fd:
            detached.serialize(StreamSerializationContext(fd))
    except OSError as exc:
        log.error("cannot write %s: %s", proof, exc)
        return None
    log.info("anchored %s with %d calendars", seal_path.name, len(answered))
    return proof


def anchor_pending(conn: sqlite3.Connection, submit: Submit = _submit) -> tuple[int, int]:
    """Stamp every seal not anchored yet. Returns (anchored, still_pending)."""
    pending = conn.execute(
        "SELECT date, version, seal_path FROM daily_seals WHERE anchored_at IS NULL ORDER BY rowid"
    ).fetchall()
    anchored = 0
    for row in pending:
        proof = stamp(Path(row["seal_path"]), submit)
        if proof is None:
            continue
        with conn:
            conn.execute(
                "UPDATE daily_seals SET anchored_at = ?, anchor_proof = ? WHERE date = ? AND version = ?",
                (datetime.now(UTC).isoformat(timespec="seconds"), str(proof), row["date"], row["version"]),
            )
        anchored += 1
    return anchored, len(pending) - anchored
