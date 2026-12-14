import json

from roupadetreino.db import save_products
from roupadetreino.models import ScrapedProduct, ScrapedVariant
from roupadetreino.report import build_report, write_report

DAY = "2026-12-14"


def variant(vid, price, in_stock, compare=None):
    return ScrapedVariant(external_id=vid, price_cents=price, currency="EUR",
                          in_stock=in_stock, size="M", colour="Black", compare_at_cents=compare)


def product(external_id, source, variants):
    return ScrapedProduct(source=source, external_id=external_id, name=f"Item {external_id}",
                          url=f"https://shop.example.com/products/{external_id}",
                          category="Tops", variants=tuple(variants), images=())


def seed(conn, day, details, status="partial",
         started="2026-12-14T14:00:00+00:00", finished="2026-12-14T16:09:00+00:00"):
    with conn:
        return conn.execute(
            "INSERT INTO runs (run_date, started_at, finished_at, status, details) VALUES (?,?,?,?,?)",
            (day, started, finished, status, json.dumps(details)),
        ).lastrowid


def seal_row(conn, day, version=1, rows=2, sha="a" * 64, anchored=None):
    with conn:
        conn.execute(
            "INSERT INTO daily_seals (date, version, row_count, sha256, snapshot_path, seal_path, "
            "created_at, anchored_at) VALUES (?,?,?,?,?,?,?,?)",
            (day, version, rows, sha, "snap.gz", "seal", "2026-12-14T16:10:00+00:00", anchored),
        )


def a_partial_run(conn):
    """YoungLA ok (one in-stock, one on-sale out-of-stock), Gymshark blocked."""
    details = {
        "youngla": {"status": "ok", "products": 2, "variants": 2, "images": 0,
                    "skipped": 1, "filtered": 0, "deactivated": 0},
        "gymshark": {"status": "blocked", "error": "429 rate limited; stopping this site"},
    }
    run_id = seed(conn, DAY, details)
    save_products(conn, run_id, DAY, [
        product("y1", "youngla", [variant("y1-m", 2000, True)]),
        product("y2", "youngla", [variant("y2-m", 3000, False, compare=4000)]),
    ])
    return run_id


def test_report_header_and_run_status(conn):
    a_partial_run(conn)
    md = build_report(conn, DAY)
    assert md.startswith("# Collection report — 2026-12-14")
    assert "status **partial**" in md
    assert "took 2h09" in md


def test_ok_store_row_has_prices_stock_and_sale(conn):
    a_partial_run(conn)
    md = build_report(conn, DAY)
    # price min/avg/max in euros, in-stock 1 of 2, one variant on sale
    assert "20.00 / 25.00 / 30.00" in md
    assert "1/2 (50%)" in md
    row = next(line for line in md.splitlines() if line.startswith("| youngla "))
    assert row.rstrip().endswith("| 1 | 1 |")      # ...on sale = 1, skipped = 1


def test_blocked_store_is_flagged_without_numbers(conn):
    a_partial_run(conn)
    md = build_report(conn, DAY)
    assert "| gymshark | **blocked** | — | — | — | — | — | — |" in md
    assert "## Needs a look" in md
    assert "**gymshark** — blocked: 429 rate limited" in md


def test_day_total(conn):
    a_partial_run(conn)
    md = build_report(conn, DAY)
    assert "**2** products · **2** price points · **50%** of variants in stock" in md


def test_seal_line_unanchored_then_anchored(conn):
    a_partial_run(conn)
    assert "Not sealed yet." in build_report(conn, DAY)
    seal_row(conn, DAY, anchored=None)
    assert "not anchored yet" in build_report(conn, DAY)
    with conn:
        conn.execute("DELETE FROM daily_seals")
    seal_row(conn, DAY, version=2, anchored="2026-12-14T16:20:00+00:00")
    md = build_report(conn, DAY)
    assert "v2 · 2 rows" in md and "anchored 2026-12-14T16:20:00+00:00" in md


def test_a_day_with_no_run(conn):
    assert "No collection run was recorded" in build_report(conn, "2026-01-01")


def test_write_report_creates_the_file(conn, tmp_path):
    a_partial_run(conn)
    path = write_report(conn, DAY, tmp_path / "reports")
    assert path == tmp_path / "reports" / "2026-12-14.md"
    assert path.read_text(encoding="utf-8").startswith("# Collection report — 2026-12-14")
