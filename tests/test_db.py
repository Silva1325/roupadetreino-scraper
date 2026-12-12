import sqlite3

import pytest

from roupadetreino.db import (
    GENDER_COLUMN, SCHEMA, SCHEMA_VERSION, SchemaError, connect, init_schema, mark_missing_inactive,
    save_products,
)
from tests.conftest import make_product, start_run


def count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_same_day_twice_creates_no_duplicates(conn):
    run = start_run(conn, "2026-12-12")
    save_products(conn, run, "2026-12-12", [make_product()])
    save_products(conn, run, "2026-12-12", [make_product(price=3500)])

    assert count(conn, "products") == 1
    assert count(conn, "variants") == 1
    assert count(conn, "product_images") == 1
    assert count(conn, "price_observations") == 1
    assert conn.execute("SELECT price_cents FROM price_observations").fetchone()[0] == 3500


def test_next_day_adds_history_not_a_new_product(conn):
    save_products(conn, start_run(conn, "2026-12-12"), "2026-12-12", [make_product(price=3800)])
    save_products(conn, start_run(conn, "2026-12-13"), "2026-12-13",
                  [make_product(name="Renamed Hoodie", price=3000)])

    assert count(conn, "products") == 1
    prices = conn.execute("SELECT date, price_cents FROM price_observations ORDER BY date").fetchall()
    assert [tuple(r) for r in prices] == [("2026-12-12", 3800), ("2026-12-13", 3000)]
    row = conn.execute("SELECT name, first_seen, last_seen FROM products").fetchone()
    assert tuple(row) == ("Renamed Hoodie", "2026-12-12", "2026-12-13")


def test_missing_product_is_deactivated_then_reactivated(conn):
    save_products(conn, start_run(conn, "2026-12-12"), "2026-12-12",
                  [make_product("p1"), make_product("p2")])
    save_products(conn, start_run(conn, "2026-12-13"), "2026-12-13", [make_product("p1")])
    assert mark_missing_inactive(conn, "teststore", "2026-12-13") == 1
    assert conn.execute("SELECT is_active FROM products WHERE external_id='p2'").fetchone()[0] == 0

    save_products(conn, start_run(conn, "2026-12-14"), "2026-12-14", [make_product("p2")])
    assert count(conn, "products") == 2
    assert conn.execute("SELECT is_active FROM products WHERE external_id='p2'").fetchone()[0] == 1


def test_deactivation_only_touches_its_own_source(conn):
    save_products(conn, start_run(conn, "2026-12-12"), "2026-12-12",
                  [make_product("p1", source="a"), make_product("p2", source="b")])
    assert mark_missing_inactive(conn, "a", "2026-12-13") == 1
    assert conn.execute("SELECT is_active FROM products WHERE source='b'").fetchone()[0] == 1


def test_strict_tables_reject_float_prices(conn):
    run = start_run(conn, "2026-12-12")
    save_products(conn, run, "2026-12-12", [make_product()])
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE price_observations SET price_cents = 19.99")


def test_init_schema_is_idempotent(conn):
    init_schema(conn)
    init_schema(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_gender_is_saved_and_updated(conn):
    p = make_product()
    save_products(conn, start_run(conn, "2026-12-12"), "2026-12-12", [p.__class__(**{**p.__dict__, "gender": "women"})])
    assert conn.execute("SELECT gender FROM products").fetchone()[0] == "women"
    save_products(conn, start_run(conn, "2026-12-13"), "2026-12-13", [p.__class__(**{**p.__dict__, "gender": "unisex"})])
    assert conn.execute("SELECT gender FROM products").fetchone()[0] == "unisex"
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE products SET gender = 'other'")


def test_version_1_database_is_migrated_keeping_its_data(tmp_path):
    old = connect(tmp_path / "old.db")
    v1_schema = SCHEMA.replace(f"    {GENDER_COLUMN},\n", "")
    assert "gender" not in v1_schema
    old.executescript(v1_schema + "\nPRAGMA user_version = 1;")
    with old:
        old.execute("INSERT INTO products (source, external_id, name, url, first_seen, last_seen) "
                    "VALUES ('a', '1', 'Old Hoodie', 'https://x', '2026-12-12', '2026-12-12')")

    init_schema(old)

    assert old.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    row = old.execute("SELECT name, gender FROM products").fetchone()
    assert tuple(row) == ("Old Hoodie", None)
    save_products(old, start_run(old, "2026-12-13"), "2026-12-13",
                  [make_product("1", source="a")])
    assert old.execute("SELECT gender FROM products").fetchone()[0] == "unisex"
    old.close()


def test_newer_database_is_refused(tmp_path):
    c = connect(tmp_path / "new.db")
    c.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(SchemaError, match="newer"):
        init_schema(c)
    c.close()
