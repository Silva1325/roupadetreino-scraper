"""Encrypted backups of the SQLite database.

Public-key encryption, so the machine that runs the collector only needs the
PUBLIC key: if it is ever compromised, old backups still can't be read. The
private key is only needed to restore, and should live somewhere else
(password manager, USB stick).

Construction (the same idea as age/HPKE), using the `cryptography` library:
- a fresh X25519 key pair per backup; Diffie-Hellman with the recipient key;
- HKDF-SHA256 derives a one-off 256-bit AES key from that shared secret;
- AES-256-GCM encrypts the file with a random 96-bit nonce; the header is
  authenticated too, so any change to the file is detected on restore.

File layout: MAGIC | ephemeral public key (32) | nonce (12) | ciphertext+tag
"""

from __future__ import annotations

import base64
import logging
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

log = logging.getLogger(__name__)

MAGIC = b"RDTBAK1\n"
_INFO = b"roupadetreino-backup-v1"
_KEY_LEN = 32
_NONCE_LEN = 12
BACKUP_SUFFIX = ".db.enc"


class BackupError(Exception):
    """Backup could not be created, or a file could not be decrypted."""


# -- keys -----------------------------------------------------------------

def generate_keypair(private_path: Path, public_path: Path) -> None:
    """Create a new key pair. Refuses to overwrite existing key files."""
    for p in (private_path, public_path):
        if p.exists():
            raise BackupError(f"refusing to overwrite existing key file {p}")
    private = X25519PrivateKey.generate()
    public_raw = private.public_key().public_bytes_raw()
    private_path.parent.mkdir(parents=True, exist_ok=True)
    public_path.parent.mkdir(parents=True, exist_ok=True)
    _write_secret(private_path, base64.b64encode(private.private_bytes_raw()) + b"\n")
    public_path.write_bytes(base64.b64encode(public_raw) + b"\n")


def load_public_key(path: Path) -> X25519PublicKey:
    return X25519PublicKey.from_public_bytes(_read_key(path))


def load_private_key(path: Path) -> X25519PrivateKey:
    return X25519PrivateKey.from_private_bytes(_read_key(path))


def _read_key(path: Path) -> bytes:
    try:
        raw = base64.b64decode(path.read_bytes().strip(), validate=True)
    except FileNotFoundError as exc:
        raise BackupError(f"key file not found: {path}") from exc
    except ValueError as exc:
        raise BackupError(f"key file {path} is not valid base64") from exc
    if len(raw) != 32:
        raise BackupError(f"key file {path} has the wrong length")
    return raw


def _write_secret(path: Path, data: bytes) -> None:
    # Owner-only permissions where the OS supports it (best effort on Windows).
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


# -- encryption -----------------------------------------------------------

def _derive_key(shared: bytes, ephemeral_pub: bytes, recipient_pub: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(), length=_KEY_LEN, salt=None,
        info=_INFO + ephemeral_pub + recipient_pub,
    ).derive(shared)


def encrypt_bytes(data: bytes, recipient: X25519PublicKey) -> bytes:
    ephemeral = X25519PrivateKey.generate()
    ephemeral_pub = ephemeral.public_key().public_bytes_raw()
    recipient_pub = recipient.public_bytes_raw()
    key = _derive_key(ephemeral.exchange(recipient), ephemeral_pub, recipient_pub)
    nonce = os.urandom(_NONCE_LEN)
    header = MAGIC + ephemeral_pub + nonce
    return header + AESGCM(key).encrypt(nonce, data, header)


def decrypt_bytes(blob: bytes, private: X25519PrivateKey) -> bytes:
    header_len = len(MAGIC) + 32 + _NONCE_LEN
    if len(blob) < header_len + 16 or not blob.startswith(MAGIC):
        raise BackupError("not a roupadetreino backup file")
    ephemeral_pub = blob[len(MAGIC):len(MAGIC) + 32]
    nonce = blob[len(MAGIC) + 32:header_len]
    header = blob[:header_len]
    try:
        shared = private.exchange(X25519PublicKey.from_public_bytes(ephemeral_pub))
    except ValueError as exc:
        raise BackupError("backup header is invalid") from exc
    key = _derive_key(shared, ephemeral_pub, private.public_key().public_bytes_raw())
    try:
        return AESGCM(key).decrypt(nonce, blob[header_len:], header)
    except InvalidTag as exc:
        raise BackupError("wrong key, or the backup file was altered/corrupted") from exc


# -- backup / restore -----------------------------------------------------

def create_backup(
    conn: sqlite3.Connection,
    backup_dir: Path,
    public_key_file: Path,
    keep: int,
    now: datetime,
    snapshots_dir: Path | None = None,
) -> Path:
    """Encrypted, consistent copy of the database; old copies beyond `keep` are removed.

    Snapshot, seal and proof files are copied as they are (they hold public
    prices, never change, and are what the seals prove), only once each.
    """
    recipient = load_public_key(public_key_file)
    backup_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        copy_path = Path(tmp) / "copy.db"
        target = sqlite3.connect(copy_path)
        try:
            conn.backup(target)   # safe even while the database is in use
        finally:
            target.close()
        encrypted = encrypt_bytes(copy_path.read_bytes(), recipient)

    out = backup_dir / f"roupadetreino-{now.strftime('%Y%m%dT%H%M%S')}{BACKUP_SUFFIX}"
    if out.exists():
        raise BackupError(f"backup {out} already exists")
    tmp_out = out.with_name(out.name + ".tmp")
    tmp_out.write_bytes(encrypted)
    os.replace(tmp_out, out)

    _prune(backup_dir, keep)
    if snapshots_dir is not None and snapshots_dir.exists():
        _copy_new_files(snapshots_dir, backup_dir / "snapshots")
    return out


def restore_backup(backup_file: Path, private_key_file: Path, destination: Path) -> None:
    if destination.exists():
        raise BackupError(f"refusing to overwrite {destination}; choose a new path")
    data = decrypt_bytes(backup_file.read_bytes(), load_private_key(private_key_file))
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)
    check = sqlite3.connect(destination)
    try:
        result = check.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        check.close()
    if result != "ok":
        raise BackupError(f"restored database failed integrity check: {result}")


def _prune(backup_dir: Path, keep: int) -> None:
    backups = sorted(backup_dir.glob(f"roupadetreino-*{BACKUP_SUFFIX}"))
    for old in backups[:-keep]:
        log.info("removing old backup %s", old.name)
        old.unlink()


def _copy_new_files(source: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for f in source.iterdir():
        if f.is_file() and not f.name.endswith(".tmp"):
            target = destination / f.name
            # .ots proofs change when upgraded; everything else is immutable.
            if not target.exists() or (f.suffix == ".ots" and f.stat().st_size != target.stat().st_size):
                shutil.copy2(f, target)
