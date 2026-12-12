import gzip

from roupadetreino.db import save_products
from roupadetreino.seal import build_snapshot, seal_day, serialize, verify_seals
from tests.conftest import make_product, start_run


def collect(conn, day, products):
    save_products(conn, start_run(conn, day), day, products)


def test_same_data_gives_same_bytes(conn):
    collect(conn, "2026-12-12", [make_product("p2"), make_product("p1")])
    first = serialize(build_snapshot(conn, "2026-12-12"))
    second = serialize(build_snapshot(conn, "2026-12-12"))
    assert first == second
    assert first.index(b'"p1"') < first.index(b'"p2"')    # fixed order


def test_seals_are_chained_and_verify(conn, tmp_path):
    collect(conn, "2026-12-12", [make_product(price=3800)])
    s1 = seal_day(conn, "2026-12-12", tmp_path, "t1")
    collect(conn, "2026-12-13", [make_product(price=3000)])
    s2 = seal_day(conn, "2026-12-13", tmp_path, "t2")

    assert s1.prev_sha256 is None
    assert s2.prev_sha256 == s1.sha256
    assert s1.snapshot_path.exists() and s1.seal_path.exists()
    assert f"sha256={s1.sha256}" in s1.seal_path.read_text()
    assert verify_seals(conn) == []


def test_snapshot_file_is_reproducible(conn, tmp_path):
    collect(conn, "2026-12-12", [make_product()])
    s = seal_day(conn, "2026-12-12", tmp_path, "t1")
    body = serialize(build_snapshot(conn, "2026-12-12"))
    assert gzip.decompress(s.snapshot_path.read_bytes()) == body
    assert gzip.compress(body, compresslevel=9, mtime=0) == s.snapshot_path.read_bytes()


def test_tampered_snapshot_is_detected(conn, tmp_path):
    collect(conn, "2026-12-12", [make_product(price=3800)])
    s = seal_day(conn, "2026-12-12", tmp_path, "t1")
    altered = gzip.decompress(s.snapshot_path.read_bytes()).replace(b"3800", b"2800")
    s.snapshot_path.write_bytes(gzip.compress(altered, mtime=0))
    assert any("does not match its hash" in p for p in verify_seals(conn))


def test_tampered_database_price_is_detected(conn, tmp_path):
    collect(conn, "2026-12-12", [make_product(price=3800)])
    seal_day(conn, "2026-12-12", tmp_path, "t1")
    with conn:
        conn.execute("UPDATE price_observations SET price_cents = 2800")
    assert any("database prices differ" in p for p in verify_seals(conn))


def test_tampered_seal_row_breaks_the_chain(conn, tmp_path):
    for day, price in [("2026-12-12", 3800), ("2026-12-13", 3000)]:
        collect(conn, day, [make_product(price=price)])
        seal_day(conn, day, tmp_path, "t")
    with conn:
        conn.execute("UPDATE daily_seals SET sha256 = 'forged' WHERE date = '2026-12-12'")
    assert any("chain broken" in p for p in verify_seals(conn))


def test_resealing_a_day_adds_a_version_and_never_overwrites(conn, tmp_path):
    collect(conn, "2026-12-12", [make_product(price=3800)])
    s1 = seal_day(conn, "2026-12-12", tmp_path, "t1")
    collect(conn, "2026-12-12", [make_product(price=3700)])    # re-run same day
    s2 = seal_day(conn, "2026-12-12", tmp_path, "t2")

    assert (s1.version, s2.version) == (1, 2)
    assert s2.prev_sha256 == s1.sha256
    assert s1.snapshot_path.exists() and s2.snapshot_path.exists()
    assert verify_seals(conn) == []      # v1 file still matches v1 hash; DB matches v2


def test_nothing_collected_means_no_seal(conn, tmp_path):
    assert seal_day(conn, "2026-12-12", tmp_path, "t1") is None


def test_later_rename_does_not_break_old_seals(conn, tmp_path):
    collect(conn, "2026-12-12", [make_product(name="Old Name")])
    seal_day(conn, "2026-12-12", tmp_path, "t1")
    collect(conn, "2026-12-13", [make_product(name="New Name")])
    assert verify_seals(conn, "2026-12-12") == []


def test_rerun_with_unchanged_data_keeps_the_existing_seal(conn, tmp_path):
    collect(conn, "2026-12-12", [make_product(price=3800)])
    assert seal_day(conn, "2026-12-12", tmp_path, "t1").version == 1
    collect(conn, "2026-12-12", [make_product(price=3800)])    # same data again
    assert seal_day(conn, "2026-12-12", tmp_path, "t2") is None
    assert conn.execute("SELECT COUNT(*) FROM daily_seals").fetchone()[0] == 1


def test_prices_for_a_day_without_a_seal_are_reported(conn, tmp_path):
    collect(conn, "2026-12-11", [make_product(price=3800)])
    seal_day(conn, "2026-12-11", tmp_path, "t1")
    collect(conn, "2026-12-12", [make_product(price=3700)])    # never sealed
    assert verify_seals(conn) == ["2026-12-12: prices in the database but no seal for that day"]
    assert verify_seals(conn, "2026-12-11") == []


def test_proof_that_does_not_belong_to_the_seal_is_reported(conn, tmp_path):
    from tests.test_anchor import FakeCalendars
    from roupadetreino.anchor import anchor_pending
    collect(conn, "2026-12-12", [make_product()])
    seal = seal_day(conn, "2026-12-12", tmp_path, "t1")
    anchor_pending(conn, FakeCalendars())
    assert verify_seals(conn) == []
    other = tmp_path / "other.seal"
    other.write_bytes(b"different")
    from roupadetreino.anchor import stamp
    proof_for_other = stamp(other, FakeCalendars())
    proof_for_other.replace(seal.seal_path.with_name(seal.seal_path.name + ".ots"))   # swapped proof
    assert any("OpenTimestamps proof" in p for p in verify_seals(conn))
