"""SQLite schema and duplicate-free writes.

Rules enforced here:
- a product is identified by (source, external_id); a returning product
  updates its row instead of creating a new one;
- at most one price observation per variant per day;
- prices are INTEGER cents (STRICT tables reject floats);
- images are stored as URLs only.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .models import ScrapedProduct

SCHEMA_VERSION = 2

# NULL only for rows saved before version 2 (filled in on the next collection).
GENDER_COLUMN = "gender TEXT CHECK (gender IS NULL OR gender IN ('women', 'men', 'unisex'))"

# Each entry upgrades the schema from version N to N+1. Additive only.
MIGRATIONS = {
    1: f"ALTER TABLE products ADD COLUMN {GENDER_COLUMN};",
}

SCHEMA = f"""
CREATE TABLE runs (
    id          INTEGER PRIMARY KEY,
    run_date    TEXT NOT NULL,                 -- collection day, YYYY-MM-DD (Lisbon)
    started_at  TEXT NOT NULL,                 -- UTC ISO timestamp
    finished_at TEXT,
    status      TEXT NOT NULL CHECK (status IN ('running', 'ok', 'partial', 'failed')),
    details     TEXT                           -- JSON: per-source result
) STRICT;

CREATE TABLE products (
    id          INTEGER PRIMARY KEY,
    source      TEXT NOT NULL,
    external_id TEXT NOT NULL,
    name        TEXT NOT NULL,
    url         TEXT NOT NULL,
    category    TEXT,
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    is_active   INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    {GENDER_COLUMN},
    UNIQUE (source, external_id)
) STRICT;

CREATE TABLE variants (
    id          INTEGER PRIMARY KEY,
    product_id  INTEGER NOT NULL REFERENCES products(id),
    external_id TEXT NOT NULL,
    size        TEXT,
    colour      TEXT,
    UNIQUE (product_id, external_id)
) STRICT;

CREATE TABLE price_observations (
    variant_id       INTEGER NOT NULL REFERENCES variants(id),
    date             TEXT NOT NULL,
    price_cents      INTEGER NOT NULL CHECK (price_cents >= 0),
    compare_at_cents INTEGER CHECK (compare_at_cents IS NULL OR compare_at_cents >= 0),
    currency         TEXT NOT NULL CHECK (length(currency) = 3),
    in_stock         INTEGER NOT NULL CHECK (in_stock IN (0, 1)),
    run_id           INTEGER NOT NULL REFERENCES runs(id),
    PRIMARY KEY (variant_id, date)
) STRICT;

CREATE INDEX idx_price_observations_date ON price_observations(date);

CREATE TABLE product_images (
    id          INTEGER PRIMARY KEY,
    product_id  INTEGER NOT NULL REFERENCES products(id),
    url         TEXT NOT NULL,
    position    INTEGER,
    colour      TEXT,
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    UNIQUE (product_id, url)
) STRICT;

CREATE TABLE daily_seals (
    date          TEXT NOT NULL,
    version       INTEGER NOT NULL,
    row_count     INTEGER NOT NULL,
    sha256        TEXT NOT NULL,
    prev_sha256   TEXT,
    snapshot_path TEXT NOT NULL,
    seal_path     TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    anchored_at   TEXT,
    anchor_proof  TEXT,
    PRIMARY KEY (date, version)
) STRICT;
"""


class SchemaError(RuntimeError):
    """The database was made by a newer version of this program."""


@dataclass(frozen=True)
class SaveStats:
    products: int
    variants: int
    images: int


def connect(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    if str(path) != ":memory:":
        # WAL lets a future website read while the collector writes.
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """Create a new database, or upgrade an existing one step by step."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == SCHEMA_VERSION:
        return
    if version > SCHEMA_VERSION:
        raise SchemaError(f"database schema version {version} is newer than this code ({SCHEMA_VERSION})")
    if version == 0:
        conn.executescript(SCHEMA + f"\nPRAGMA user_version = {SCHEMA_VERSION};")
        return
    while version < SCHEMA_VERSION:
        # One transaction per step: the version number only moves if the change applied.
        conn.executescript(f"BEGIN;\n{MIGRATIONS[version]}\nPRAGMA user_version = {version + 1};\nCOMMIT;")
        version += 1


def save_products(
    conn: sqlite3.Connection,
    run_id: int,
    day: str,
    products: list[ScrapedProduct],
) -> SaveStats:
    """Upsert products, variants, images and today's prices in one transaction."""
    n_variants = n_images = 0
    with conn:
        for product in products:
            product_id = conn.execute(
                """
                INSERT INTO products (source, external_id, name, url, category, gender,
                                      first_seen, last_seen, is_active)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT (source, external_id) DO UPDATE SET
                    name = excluded.name,
                    url = excluded.url,
                    category = excluded.category,
                    gender = excluded.gender,
                    last_seen = excluded.last_seen,
                    is_active = 1
                RETURNING id
                """,
                (product.source, product.external_id, product.name, product.url,
                 product.category, product.gender, day, day),
            ).fetchone()[0]

            for variant in product.variants:
                variant_id = conn.execute(
                    """
                    INSERT INTO variants (product_id, external_id, size, colour)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT (product_id, external_id) DO UPDATE SET
                        size = excluded.size,
                        colour = excluded.colour
                    RETURNING id
                    """,
                    (product_id, variant.external_id, variant.size, variant.colour),
                ).fetchone()[0]
                conn.execute(
                    """
                    INSERT INTO price_observations (variant_id, date, price_cents,
                        compare_at_cents, currency, in_stock, run_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (variant_id, date) DO UPDATE SET
                        price_cents = excluded.price_cents,
                        compare_at_cents = excluded.compare_at_cents,
                        currency = excluded.currency,
                        in_stock = excluded.in_stock,
                        run_id = excluded.run_id
                    """,
                    (variant_id, day, variant.price_cents, variant.compare_at_cents,
                     variant.currency, int(variant.in_stock), run_id),
                )
                n_variants += 1

            for image in product.images:
                conn.execute(
                    """
                    INSERT INTO product_images (product_id, url, position, colour,
                                                first_seen, last_seen)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT (product_id, url) DO UPDATE SET
                        position = excluded.position,
                        colour = excluded.colour,
                        last_seen = excluded.last_seen
                    """,
                    (product_id, image.url, image.position, image.colour, day, day),
                )
                n_images += 1
    return SaveStats(products=len(products), variants=n_variants, images=n_images)


def mark_missing_inactive(conn: sqlite3.Connection, source: str, day: str) -> int:
    """Products of `source` not seen on `day` are marked inactive (never deleted)."""
    with conn:
        cur = conn.execute(
            "UPDATE products SET is_active = 0 "
            "WHERE source = ? AND last_seen < ? AND is_active = 1",
            (source, day),
        )
    return cur.rowcount
