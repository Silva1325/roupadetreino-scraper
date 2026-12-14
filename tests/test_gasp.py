import copy
import json
from contextlib import contextmanager
from decimal import Decimal

import pytest

from roupadetreino.browser import PageGoneError, ProductNotFoundError, RenderedPage
from roupadetreino.http import BlockedError, FetchError
from roupadetreino.sources.gasp import (
    API_PRODUCT, GaspScraper, NotForSaleError, page_product_id, parse_page, parse_product)

from .conftest import FIXTURES

BASE = "https://www.gaspofficial.com"
API = json.loads((FIXTURES / "gasp_product.json").read_text(encoding="utf-8"), parse_float=Decimal)
RULES = (("Accessories", "unisex"), ("Apparel", "men"))


def api(product_id="90001", **changes):
    data = copy.deepcopy(API)
    data["product"]["product"] = product_id
    for item in data["product"]["items"]:
        item["item"] = item["item"].replace("90001", product_id)
    data["product"].update(changes)
    return data


def html(product_id="90001"):
    data = {"props": {"pageProps": {"product": {"product": product_id, "name": "Training tee"}}}}
    return f'<html><body><script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></body></html>'


def rendered(product_id="90001", captured=None, url=None):
    return RenderedPage(url=url or f"{BASE}/p/p{product_id}", html=html(product_id),
                        captured=[api(product_id)] if captured is None else captured)


# -- one product -------------------------------------------------------------

def test_parses_a_product_with_sizes_stock_and_discount():
    product = parse_product(API["product"], f"{BASE}/p/training-tee-black?utm=x", "gasp", RULES)

    assert (product.external_id, product.name, product.category) == ("90001", "Training tee", "Apparel:T-shirts")
    assert product.url == f"{BASE}/p/training-tee-black"          # no query string
    assert product.gender == "men"                                 # from gender_by_category
    s, m, l = product.variants
    assert (s.external_id, s.size, s.colour, s.in_stock) == ("90001-1001", "S", "Black", False)
    assert (m.in_stock, l.in_stock) == (True, True)
    assert {(v.price_cents, v.compare_at_cents, v.currency) for v in product.variants} == {(3490, 4990, "EUR")}
    # each image once, in order
    assert [(i.url, i.position, i.colour) for i in product.images] == [
        ("https://cdn.example.com/images/90001_1.jpg", 1, "Black"),
        ("https://cdn.example.com/images/90001_2.jpg", 2, "Black"),
    ]


def test_without_a_gender_rule_or_signal_a_product_is_unisex():
    raw = api(categoryName=["Accessories", "Straps & Wraps"], name="Lifting straps")["product"]
    assert parse_product(raw, f"{BASE}/p/x", "gasp", RULES).gender == "unisex"


def test_sale_items_take_the_gender_of_their_other_categories():
    raw = api(categoryName=["Sale", "Tees"], categories=[
        {"name": ["Sale", "Tees"]}, {"name": ["Apparel", "T-shirts"]}])["product"]
    product = parse_product(raw, f"{BASE}/p/x", "gasp", RULES)
    assert (product.category, product.gender) == ("Sale:Tees", "men")


def test_the_main_category_rule_wins_over_other_categories():
    raw = api(categoryName=["Accessories", "Belts & Bags"], name="Lifting belt", categories=[
        {"name": ["Apparel", "Shop All"]}, {"name": ["Accessories", "Belts & Bags"]}])["product"]
    assert parse_product(raw, f"{BASE}/p/x", "gasp", RULES).gender == "unisex"


def test_a_was_price_equal_to_the_price_is_not_a_discount():
    raw = api(priceBeforeDiscount="34.90 EUR", priceBeforeDiscountAsNumber=Decimal("34.90"))["product"]
    assert {v.compare_at_cents for v in parse_product(raw, f"{BASE}/p/x", "gasp").variants} == {None}


@pytest.mark.parametrize("changes, message", [
    ({"price": "34.90"}, "states no currency"),
    ({"priceAsNumber": 34.9}, "not a number"),           # a float would be inexact: refused
    ({"priceBeforeDiscount": "49.90 USD"}, "another currency"),
    ({"items": []}, "no sizes"),
    ({"name": ""}, "no name"),
])
def test_bad_product_data_is_an_error(changes, message):
    with pytest.raises(ValueError, match=message):
        parse_product(api(**changes)["product"], f"{BASE}/p/x", "gasp")


def test_a_product_with_no_price_is_not_for_sale_here():
    # Centra serves the page in every market but prices it only where the store sells.
    raw = api(price=None, priceAsNumber=None)["product"]
    with pytest.raises(NotForSaleError, match="not for sale"):
        parse_product(raw, f"{BASE}/p/x", "gasp")


def test_unknown_stock_value_is_an_error():
    raw = api()["product"]
    raw["items"][0]["stock"] = "maybe"
    with pytest.raises(ValueError, match="unknown stock"):
        parse_product(raw, f"{BASE}/p/x", "gasp")


def test_numeric_stock_counts_units():
    raw = api()["product"]
    raw["items"][0]["stock"] = 0
    raw["items"][1]["stock"] = 3
    assert [v.in_stock for v in parse_product(raw, f"{BASE}/p/x", "gasp").variants] == [False, True, True]


# -- one rendered page ---------------------------------------------------------

def test_page_uses_the_api_answer_for_its_own_product():
    page = rendered("90001", captured=[api("80000"), api("90001")])   # a related product answered first
    assert parse_page(page, "gasp").external_id == "90001"


def test_page_without_its_own_api_answer_is_an_error():
    with pytest.raises(ValueError, match="no data for product 90001"):
        parse_page(rendered("90001", captured=[api("80000")]), "gasp")


def test_page_without_next_data_is_an_error():
    assert page_product_id("<html>nothing here</html>") is None
    with pytest.raises(ValueError, match="no product data"):
        parse_page(RenderedPage(url=f"{BASE}/p/x", html="<html></html>", captured=[api()]), "gasp")


def test_api_pattern_matches_the_product_call_only():
    assert API_PRODUCT.search("/gasp/api/checkout-api-rc-new/products/35298")
    assert not API_PRODUCT.search("/gasp/api/checkout-api-rc-new/products")
    assert not API_PRODUCT.search("/gasp/api/checkout-api-rc-new/languages/en")


# -- the whole store -----------------------------------------------------------

class Response:
    def __init__(self, content):
        self.content = content


class FakeClient:
    def __init__(self, sitemap_urls, disallowed=()):
        body = "<urlset>" + "".join(f"<url><loc>{u}</loc></url>" for u in sitemap_urls) + "</urlset>"
        self.files = {f"{BASE}/sitemap.xml": body.encode()}
        self.disallowed = set(disallowed)

    def allowed(self, url):
        return url not in self.disallowed

    def get(self, url, params=None):
        return Response(self.files[url])


class FakeBrowser:
    """Serves rendered pages by URL; a page may be an exception to raise."""

    def __init__(self, pages):
        self.pages = pages
        self.rendered = []
        self.hosts = None

    def factory(self, client, hosts):
        self.hosts = hosts

        @contextmanager
        def opened():
            yield self
        return opened()

    def render(self, url, capture):
        assert capture is API_PRODUCT
        self.rendered.append(url)
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return page


def scraper(browser, **kw):
    return GaspScraper(source="gasp", base_url=BASE + "/", currency="EUR", api_host="sfgroup.centra.com",
                       gender_by_category=RULES, browser_factory=browser.factory, **kw)


def page_url(n):
    return f"{BASE}/p/product-{n}"


def test_fetch_renders_every_product_page_in_the_sitemap():
    urls = [page_url(1), page_url(2), f"{BASE}/c/apparel", "https://other.example.com/p/x",
            page_url(1) + "?ref=x", page_url(3)]
    browser = FakeBrowser({page_url(1): rendered("1"), page_url(2): rendered("2"), page_url(3): rendered("1")})
    result = scraper(browser).fetch(FakeClient(urls))

    assert browser.rendered == [page_url(1), page_url(2), page_url(3)]   # /p/ only, own host, once each
    assert browser.hosts == frozenset({"www.gaspofficial.com", "sfgroup.centra.com"})
    assert [p.external_id for p in result.products] == ["1", "2"]         # the same product only once
    assert result.skipped == []


def test_robots_disallowed_page_is_not_rendered():
    browser = FakeBrowser({page_url(1): rendered("1")})
    result = scraper(browser).fetch(FakeClient([page_url(1), page_url(2)], disallowed={page_url(2)}))
    assert browser.rendered == [page_url(1)]
    assert "robots.txt" in result.skipped[0]


def test_pages_that_are_gone_are_skipped_without_counting_as_failures():
    pages = {page_url(n): PageGoneError("404") for n in range(20)}
    pages[page_url(99)] = rendered("99")
    result = scraper(browser := FakeBrowser(pages)).fetch(FakeClient(list(pages)))
    assert [p.external_id for p in result.products] == ["99"]
    assert len(result.skipped) == 20 and len(browser.rendered) == 21


def test_a_few_failures_are_tolerated():
    pages = {page_url(n): rendered(str(n)) for n in range(30)}
    pages[page_url(0)] = FetchError("timeout")
    result = scraper(FakeBrowser(pages)).fetch(FakeClient(list(pages)))
    assert len(result.products) == 29 and len(result.skipped) == 1


def test_too_many_failures_save_nothing():
    pages = {page_url(n): rendered(str(n)) for n in range(40)}
    for n in range(11):
        pages[page_url(n)] = FetchError("timeout")
    with pytest.raises(FetchError, match="11 of 40 product pages failed"):
        scraper(FakeBrowser(pages)).fetch(FakeClient(list(pages)))


def test_a_site_that_keeps_failing_is_abandoned_early():
    pages = {page_url(n): FetchError("timeout") for n in range(200)}
    browser = FakeBrowser(pages)
    with pytest.raises(FetchError, match="probably changed"):
        scraper(browser).fetch(FakeClient(list(pages)))
    assert len(browser.rendered) == 25


def test_blocked_stops_the_store():
    pages = {page_url(1): rendered("1"), page_url(2): BlockedError("403"), page_url(3): rendered("3")}
    browser = FakeBrowser(pages)
    with pytest.raises(BlockedError):
        scraper(browser).fetch(FakeClient(list(pages)))
    assert page_url(3) not in browser.rendered


def test_prices_in_another_currency_save_nothing():
    data = api("1", price="44.00 USD", priceBeforeDiscount="44.00 USD")
    browser = FakeBrowser({page_url(1): rendered("1", captured=[data])})
    with pytest.raises(FetchError, match="priced in USD"):
        scraper(browser).fetch(FakeClient([page_url(1)]))


def test_products_not_sold_here_do_not_count_as_failures():
    # Two signals, neither a scraping failure: the data call 404s (ProductNotFoundError),
    # or it answers 200 with no price (NotForSaleError, raised while parsing).
    pages = {page_url(n): rendered(str(n)) for n in range(30)}
    pages[page_url(0)] = ProductNotFoundError("not sold in this market")
    pages[page_url(1)] = rendered("1", captured=[api("1", price=None, priceAsNumber=None)])
    result = scraper(FakeBrowser(pages)).fetch(FakeClient(list(pages)))

    assert len(result.products) == 28
    assert len(result.skipped) == 2 and all("not for sale" in s or "not sold" in s for s in result.skipped)


def test_too_many_products_not_for_sale_save_nothing():
    pages = {page_url(n): rendered(str(n)) for n in range(40)}
    for n in range(9):                        # 9 of 40 = 22.5%, above the 20% guard
        pages[page_url(n)] = ProductNotFoundError("not sold in this market")
    with pytest.raises(FetchError, match="were not for sale"):
        scraper(FakeBrowser(pages)).fetch(FakeClient(list(pages)))


def test_empty_sitemap_is_an_error():
    with pytest.raises(FetchError, match="no product page"):
        scraper(FakeBrowser({})).fetch(FakeClient([f"{BASE}/c/apparel"]))
