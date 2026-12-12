import copy

import pytest

from roupadetreino.http import FetchError
from roupadetreino.sources.shopify import ShopifyScraper


class FakeClient:
    """Serves prepared /products.json pages and single product pages, and records requests.

    A product page not given explicitly is built from the list data, with the
    currency stated as `page_currency` (None = the page does not state it).
    """

    def __init__(self, pages, page_currency="EUR", product_pages=None):
        self.pages = pages
        self.page_currency = page_currency
        self.product_pages = product_pages or {}
        self.list_calls = []
        self.product_calls = []

    def get_json(self, url, params=None):
        if url.endswith("/products.json"):
            self.list_calls.append((url, params))
            page = params["page"]
            return self.pages[page - 1] if page <= len(self.pages) else {"products": []}
        self.product_calls.append(url)
        handle = url.rsplit("/", 1)[-1].removesuffix(".json")
        if handle in self.product_pages:
            return self.product_pages[handle]
        raw = next(p for page in self.pages for p in page["products"] if p.get("handle") == handle)
        product = copy.deepcopy(raw)
        for v in product["variants"]:
            if self.page_currency is not None:
                v["price_currency"] = self.page_currency
        return {"product": product}


def scraper(**kw):
    return ShopifyScraper(source="example", base_url="https://shop.example.com/", currency="EUR", **kw)


# -- parsing ------------------------------------------------------------------

def test_parses_products_variants_and_images(shopify_page):
    result = scraper().fetch(FakeClient([shopify_page]))

    assert [p.external_id for p in result.products] == ["1001", "1002"]
    assert len(result.skipped) == 1 and "1003" in result.skipped[0]

    hoodie = result.products[0]
    assert hoodie.name == "Example Training Hoodie"
    assert hoodie.url == "https://shop.example.com/products/example-training-hoodie"
    assert hoodie.category == "Hoodies"

    black_s, black_m, grey_s = hoodie.variants
    assert (black_s.colour, black_s.size, black_s.price_cents, black_s.compare_at_cents) == ("Black", "S", 4500, 6000)
    assert black_s.in_stock is True and black_m.in_stock is False
    assert grey_s.price_cents == 4999 and grey_s.compare_at_cents is None
    assert all(v.currency == "EUR" for v in hoodie.variants)

    # images: colour derived from linked variants, http URL dropped
    assert [(i.url.split("/")[-1], i.colour) for i in hoodie.images] == [
        ("hoodie-black.jpg?v=1", "Black"),
        ("hoodie-grey.jpg?v=1", "Grey"),
        ("hoodie-detail.jpg?v=1", None),
    ]


def test_gender_from_tags_as_list_or_string(shopify_page):
    hoodie, shorts = scraper().fetch(FakeClient([shopify_page])).products
    assert hoodie.gender == "women"      # tags as a list
    assert shorts.gender == "men"        # tags as a comma-separated string


def test_default_title_option_and_zero_compare_price(shopify_page):
    shorts = scraper().fetch(FakeClient([shopify_page])).products[1]
    (variant,) = shorts.variants
    assert variant.size is None and variant.colour is None
    assert variant.price_cents == 2500
    assert variant.compare_at_cents is None
    assert shorts.category is None


# -- pages --------------------------------------------------------------------

def test_paginates_until_empty_page_and_skips_repeats(shopify_page):
    client = FakeClient([shopify_page, shopify_page])
    result = scraper().fetch(client)
    assert len(client.list_calls) == 3                 # page 1, page 2, empty page 3
    assert client.list_calls[0] == ("https://shop.example.com/products.json", {"limit": 250, "page": 1})
    assert len(result.products) == 2                   # repeats on page 2 ignored


def test_never_returns_partial_catalogue(shopify_page):
    with pytest.raises(FetchError, match="max_pages"):
        scraper(max_pages=1).fetch(FakeClient([shopify_page, shopify_page]))


def test_non_shopify_response_is_an_error():
    with pytest.raises(FetchError, match="not a Shopify"):
        scraper().fetch(FakeClient([{"something": "else"}]))


def test_market_path_reads_the_country_store(shopify_page):
    client = FakeClient([shopify_page])
    result = scraper(market_path="/en-pt").fetch(client)
    assert client.list_calls[0][0] == "https://shop.example.com/en-pt/products.json"
    assert result.products[0].url == "https://shop.example.com/en-pt/products/example-training-hoodie"
    assert client.product_calls == ["https://shop.example.com/en-pt/products/example-shorts.json"]


# -- currency confirmation ----------------------------------------------------

def test_one_product_page_confirms_currency_and_price(shopify_page):
    client = FakeClient([shopify_page], page_currency="EUR")
    result = scraper().fetch(client)
    assert len(result.products) == 2
    assert client.product_calls == ["https://shop.example.com/products/example-shorts.json"]  # last product


def test_product_page_in_another_currency_saves_nothing(shopify_page):
    with pytest.raises(FetchError, match="says USD, config says EUR"):
        scraper().fetch(FakeClient([shopify_page], page_currency="USD"))


def test_market_store_must_state_the_currency(shopify_page):
    with pytest.raises(FetchError, match="does not state the currency"):
        scraper(market_path="/en-pt").fetch(FakeClient([shopify_page], page_currency=None))


def test_single_market_store_without_stated_currency_is_trusted(shopify_page):
    result = scraper().fetch(FakeClient([shopify_page], page_currency=None))
    assert len(result.products) == 2


def test_product_page_price_must_match_the_list(shopify_page):
    page = {"product": {"variants": [{"id": 2004, "price": "27.00", "price_currency": "EUR"}]}}
    client = FakeClient([shopify_page], product_pages={"example-shorts": page})
    with pytest.raises(FetchError, match=r"price \(2700\) differs from the list \(2500\)"):
        scraper().fetch(client)


def test_unreadable_product_page_saves_nothing(shopify_page):
    client = FakeClient([shopify_page], product_pages={"example-shorts": {"unexpected": True}})
    with pytest.raises(FetchError, match="could not read"):
        scraper().fetch(client)


def raw_product(price_currency):
    return {"id": 9, "title": "Legging", "handle": "legging", "product_type": "Women:Leggings",
            "options": [], "variants": [{"id": 90, "price": "102.00", "available": True,
                                         "price_currency": price_currency}], "images": []}


def test_currency_stated_in_the_list_must_match_config():
    with pytest.raises(FetchError, match="lists prices in USD"):
        scraper().fetch(FakeClient([{"products": [raw_product("USD")]}]))
    result = scraper().fetch(FakeClient([{"products": [raw_product("EUR")]}]))
    assert result.products[0].variants[0].currency == "EUR"


def test_invalid_currency_field_falls_back_to_config():
    result = scraper().fetch(FakeClient([{"products": [raw_product("euros")]}]))
    assert result.products[0].variants[0].currency == "EUR"


def test_was_price_equal_to_the_price_is_not_a_discount():
    raw = raw_product("EUR")
    raw["variants"][0]["compare_at_price"] = "102.00"
    result = scraper().fetch(FakeClient([{"products": [raw]}]))
    assert result.products[0].variants[0].compare_at_cents is None
