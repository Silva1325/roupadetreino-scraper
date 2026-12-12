import sqlite3
from datetime import UTC, datetime

import pytest

from roupadetreino.backup import (
    BackupError, create_backup, decrypt_bytes, encrypt_bytes, generate_keypair,
    load_private_key, load_public_key, restore_backup,
)
from roupadetreino.db import save_products
from tests.conftest import make_product, start_run


@pytest.fixture
def keys(tmp_path):
    private, public = tmp_path / "keys" / "private.key", tmp_path / "keys" / "public.key"
    generate_keypair(private, public)
    return private, public


def test_encrypt_decrypt_roundtrip(keys):
    private, public = keys
    blob = encrypt_bytes(b"secret data", load_public_key(public))
    assert b"secret data" not in blob
    assert decrypt_bytes(blob, load_private_key(private)) == b"secret data"


def test_each_backup_uses_a_fresh_key_and_nonce(keys):
    _, public = keys
    pub = load_public_key(public)
    assert encrypt_bytes(b"same", pub) != encrypt_bytes(b"same", pub)


def test_wrong_key_and_tampering_are_detected(keys, tmp_path):
    private, public = keys
    blob = encrypt_bytes(b"secret data", load_public_key(public))

    other_private, other_public = tmp_path / "o" / "priv.key", tmp_path / "o" / "pub.key"
    generate_keypair(other_private, other_public)
    with pytest.raises(BackupError, match="wrong key"):
        decrypt_bytes(blob, load_private_key(other_private))

    tampered = blob[:-1] + bytes([blob[-1] ^ 1])
    with pytest.raises(BackupError):
        decrypt_bytes(tampered, load_private_key(private))
    with pytest.raises(BackupError, match="not a roupadetreino backup"):
        decrypt_bytes(b"garbage", load_private_key(private))


def test_keygen_refuses_to_overwrite(keys):
    private, public = keys
    with pytest.raises(BackupError, match="refusing to overwrite"):
        generate_keypair(private, public)


def test_backup_and_restore_database(conn, keys, tmp_path):
    private, public = keys
    save_products(conn, start_run(conn, "2026-12-12"), "2026-12-12", [make_product()])
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    (snapshots / "2026-12-12.v1.seal").write_text("seal")

    out = create_backup(conn, tmp_path / "backups", public, keep=5,
                        now=datetime(2026, 12, 12, 6, 0, tzinfo=UTC), snapshots_dir=snapshots)
    assert out.name == "roupadetreino-20261212T060000.db.enc"
    assert b"Test Hoodie" not in out.read_bytes()
    assert (tmp_path / "backups" / "snapshots" / "2026-12-12.v1.seal").exists()

    restored = tmp_path / "restored.db"
    restore_backup(out, private, restored)
    check = sqlite3.connect(restored)
    assert check.execute("SELECT name FROM products").fetchone()[0] == "Test Hoodie"
    check.close()

    with pytest.raises(BackupError, match="refusing to overwrite"):
        restore_backup(out, private, restored)


def test_old_backups_are_pruned(conn, keys, tmp_path):
    _, public = keys
    for hour in range(4):
        create_backup(conn, tmp_path / "b", public, keep=2,
                      now=datetime(2026, 12, 12, hour, 0, tzinfo=UTC))
    names = sorted(p.name for p in (tmp_path / "b").glob("*.db.enc"))
    assert names == ["roupadetreino-20261212T020000.db.enc", "roupadetreino-20261212T030000.db.enc"]
