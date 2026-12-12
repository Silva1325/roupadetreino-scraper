import json
from pathlib import Path

import pytest

from roupadetreino.db import connect, init_schema
from roupadetreino.models import ScrapedImage, ScrapedProduct, ScrapedVariant

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "test.db")
    init_schema(c)
    yield c
    c.close()


@pytest.fixture
def shopify_page():
    return json.loads((FIXTURES / "shopify_products.json").read_text(encoding="utf-8"))


def make_product(external_id="p1", name="Test Hoodie", price=3800, in_stock=True,
                 source="teststore", variants=None, images=None):
    variants = variants or (
        ScrapedVariant(external_id=f"{external_id}-m", price_cents=price, currency="EUR",
                       in_stock=in_stock, size="M", colour="Black"),
    )
    images = images if images is not None else (
        ScrapedImage(url=f"https://cdn.example.com/{external_id}.jpg?v=1", position=1, colour="Black"),
    )
    return ScrapedProduct(source=source, external_id=external_id, name=name,
                          url=f"https://shop.example.com/products/{external_id}",
                          category="Hoodies", variants=tuple(variants), images=tuple(images))


def start_run(conn, day):
    with conn:
        return conn.execute(
            "INSERT INTO runs (run_date, started_at, status) VALUES (?, '2026-01-01T00:00:00+00:00', 'running')",
            (day,),
        ).lastrowid
