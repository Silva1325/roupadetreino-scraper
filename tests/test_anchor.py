import hashlib

from opentimestamps.core.notary import PendingAttestation
from opentimestamps.core.serialize import StreamDeserializationContext
from opentimestamps.core.timestamp import DetachedTimestampFile, Timestamp

from roupadetreino.anchor import CALENDARS, anchor_pending, stamp


class FakeCalendars:
    """Answers like a calendar server (a pending attestation), except the URLs listed as down."""

    def __init__(self, down=()):
        self.down = set(down)
        self.digests = []

    def __call__(self, url, digest):
        self.digests.append(digest)
        if url in self.down:
            raise OSError("connection refused")
        answer = Timestamp(digest)
        answer.attestations.add(PendingAttestation(url))
        return answer


def read_proof(path):
    with open(path, "rb") as fd:
        return DetachedTimestampFile.deserialize(StreamDeserializationContext(fd))


def test_writes_a_standard_ots_proof_for_the_seal_file(tmp_path):
    seal = tmp_path / "2026-12-12.v1.seal"
    seal.write_bytes(b"roupadetreino-seal-v1\n...")
    calendars = FakeCalendars()

    proof = stamp(seal, calendars)

    assert proof == tmp_path / "2026-12-12.v1.seal.ots"
    parsed = read_proof(proof)
    assert parsed.file_digest == hashlib.sha256(seal.read_bytes()).digest()
    pending = {a.uri for _, a in parsed.timestamp.all_attestations()}
    assert pending == set(CALENDARS)


def test_only_a_nonced_hash_is_sent_never_the_data(tmp_path):
    seal = tmp_path / "s.seal"
    seal.write_bytes(b"secret-ish content")
    calendars = FakeCalendars()
    stamp(seal, calendars)
    file_hash = hashlib.sha256(seal.read_bytes()).digest()
    assert all(len(d) == 32 and d != file_hash for d in calendars.digests)
    assert len(set(calendars.digests)) == 1          # same digest to every calendar


def test_two_calendars_are_enough(tmp_path):
    seal = tmp_path / "s.seal"
    seal.write_bytes(b"x")
    assert stamp(seal, FakeCalendars(down=CALENDARS[:2])) is not None


def test_fewer_than_two_answers_writes_nothing(tmp_path):
    seal = tmp_path / "s.seal"
    seal.write_bytes(b"x")
    assert stamp(seal, FakeCalendars(down=CALENDARS[:3])) is None
    assert not (tmp_path / "s.seal.ots").exists()


def test_existing_proof_is_never_overwritten(tmp_path):
    seal = tmp_path / "s.seal"
    seal.write_bytes(b"x")
    (tmp_path / "s.seal.ots").write_bytes(b"old proof")
    assert stamp(seal, FakeCalendars()) is None
    assert (tmp_path / "s.seal.ots").read_bytes() == b"old proof"


def add_seal(conn, tmp_path, day):
    seal = tmp_path / f"{day}.v1.seal"
    seal.write_bytes(day.encode())
    conn.execute(
        "INSERT INTO daily_seals (date, version, row_count, sha256, prev_sha256, snapshot_path, seal_path, created_at)"
        " VALUES (?, 1, 0, ?, NULL, 'snap', ?, '2026-12-12T00:00:00+00:00')",
        (day, "0" * 64, str(seal)),
    )
    conn.commit()


def test_anchor_pending_marks_only_anchored_seals(conn, tmp_path):
    add_seal(conn, tmp_path, "2026-12-11")
    add_seal(conn, tmp_path, "2026-12-12")
    assert anchor_pending(conn, FakeCalendars(down=CALENDARS)) == (0, 2)
    assert anchor_pending(conn, FakeCalendars()) == (2, 0)
    rows = conn.execute("SELECT anchored_at, anchor_proof FROM daily_seals").fetchall()
    assert all(r["anchored_at"] and r["anchor_proof"].endswith(".seal.ots") for r in rows)
    assert anchor_pending(conn, FakeCalendars()) == (0, 0)   # nothing left to do


def test_existing_proof_for_this_seal_is_reused(tmp_path):
    seal = tmp_path / "s.seal"
    seal.write_bytes(b"x")
    first = stamp(seal, FakeCalendars())
    calendars = FakeCalendars()
    assert stamp(seal, calendars) == first          # e.g. the database update was lost
    assert calendars.digests == []                  # nothing sent again
