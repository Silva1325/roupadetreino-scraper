import json
from contextlib import contextmanager

import pytest

from roupadetreino.browser import PageGoneError, RenderedPage
from roupadetreino.http import BlockedError, FetchError
from roupadetreino.sources.shopify_pages import ShopifyPagesScraper, parse_page

from .conftest import FIXTURES

BASE = "https://eu.youngla.com"


# -- building a product page ---------------------------------------------------

def offer(name="Black / XSmall", price=28.0, currency="EUR", availability="InStock",
          sku="W1-BLK-XS", variant="111"):
    return {"@type": "Offer", "name": name, "price": price, "priceCurrency": currency,
            "availability": f"https://schema.org/{availability}", "sku": sku,
            "url": f"{BASE}/products/w1?variant={variant}"}


def jsonld(name="Baby Tee", category="Tops", pid="900", image=("https://img.example.com/1.jpg",),
           offers=None):
    node = {"@context": "https://schema.org", "@type": "Product", "productID": pid,
            "name": name, "category": category, "image": list(image),
            "offers": offers if offers is not None else [offer()]}
    return f'<script type="application/ld+json">{json.dumps(node)}</script>'


def variant(vid="111", o1="Black", o2="XSmall", price=2800, compare=None, available=False,
            sku="W1-BLK-XS", image="//cdn.example.com/a.jpg"):
    return {"id": vid, "title": f"{o1} / {o2}", "option1": o1, "option2": o2, "option3": None,
            "sku": sku, "price": price, "compare_at_price": compare, "available": available,
            "featured_image": {"src": image} if image else None}


def theme(variants, options='["Color","Size"]'):
    return (f'<script>var productGroup = {{}}; var Variants = {json.dumps(variants)};'
            f' var product = {{"options":{options}}};</script>')


def page(jsonld_html="", theme_html=""):
    return f"<html><body>{jsonld_html}{theme_html}</body></html>"


# -- one page: the theme variants path -----------------------------------------

def test_parses_variants_sizes_colours_price_stock_from_the_theme_json():
    variants = [
        variant("111", "Black", "XSmall", price=2800, available=False),
        variant("112", "Black", "Small", price=2800, compare=3500, available=True, sku="W1-BLK-S"),
        variant("113", "Pink", "Medium", price=3000, available=True, sku="W1-PNK-M", image="//cdn.example.com/b.jpg"),
    ]
    product = parse_page(page(jsonld(), theme(variants)), f"{BASE}/products/w1?variant=111", "youngla")

    assert (product.external_id, product.name, product.category) == ("900", "Baby Tee", "Tops")
    assert product.url == f"{BASE}/products/w1"                 # query dropped
    xs, s, m = product.variants
    assert (xs.external_id, xs.size, xs.colour, xs.in_stock) == ("111", "XSmall", "Black", False)
    assert (xs.price_cents, xs.compare_at_cents, xs.currency) == (2800, None, "EUR")
    assert (s.in_stock, s.compare_at_cents) == (True, 3500)     # on sale
    assert (m.colour, m.size, m.price_cents, m.in_stock) == ("Pink", "Medium", 3000, True)
    assert [(i.url, i.colour) for i in product.images] == [
        ("https://cdn.example.com/a.jpg", "Black"),
        ("https://cdn.example.com/b.jpg", "Pink"),
        ("https://img.example.com/1.jpg", None),               # the JSON-LD product image, last
    ]


def test_was_price_not_above_the_price_is_not_a_discount():
    variants = [variant(compare=2800, price=2800), variant("112", price=2800, compare=2000, sku="x")]
    product = parse_page(page(jsonld(), theme(variants)), f"{BASE}/products/w1", "youngla")
    assert [v.compare_at_cents for v in product.variants] == [None, None]


def test_option_order_is_read_from_the_page_not_assumed():
    # Here Size is option1 and Colour is option2; the page's options list says so.
    variants = [variant("111", o1="Medium", o2="Pink")]
    html = page(jsonld(), theme(variants, options='["Size","Color"]'))
    (v,) = parse_page(html, f"{BASE}/products/w1", "youngla").variants
    assert (v.size, v.colour) == ("Medium", "Pink")


def test_a_theme_price_that_is_not_whole_cents_is_an_error():
    variants = [variant(price="28.00")]            # a string would be read as the wrong amount
    with pytest.raises(ValueError, match="whole cents"):
        parse_page(page(jsonld(), theme(variants)), f"{BASE}/products/w1", "youngla")


# -- one page: the JSON-LD fallback (no theme variants) ------------------------

def test_falls_back_to_jsonld_offers_when_the_page_has_no_theme_variants():
    offers = [offer(name="Blue / Large", price=19.99, availability="OutOfStock", sku="S2", variant="222"),
              offer(name="Blue / XLarge", price=19.99, sku="S3", variant="223")]
    product = parse_page(page(jsonld(offers=offers)), f"{BASE}/products/w1", "youngla")

    large, xl = product.variants
    assert (large.external_id, large.colour, large.size, large.in_stock) == ("222", "Blue", "Large", False)
    assert (large.price_cents, large.compare_at_cents) == (1999, None)   # exact; no "was" price
    assert (xl.external_id, xl.in_stock) == ("223", True)


# -- one page: errors ----------------------------------------------------------

def test_page_without_product_data_is_an_error():
    with pytest.raises(ValueError, match="no schema.org product data"):
        parse_page("<html><body>nothing</body></html>", f"{BASE}/products/w1", "youngla")


def test_page_that_states_no_currency_is_an_error():
    offers = [{"@type": "Offer", "name": "Black / XSmall", "price": 28.0,
               "availability": "https://schema.org/InStock", "sku": "x", "url": f"{BASE}/products/w1?variant=1"}]
    with pytest.raises(ValueError, match="no currency"):
        parse_page(page(jsonld(offers=offers), theme([variant()])), f"{BASE}/products/w1", "youngla")


def test_the_real_youngla_page_parses():
    html = (FIXTURES / "youngla_product.html").read_text(encoding="utf-8")
    product = parse_page(html, f"{BASE}/products/w442", "youngla")

    assert product.external_id == "8980882850071"
    assert product.name == "W442 - Love Sets - Baby Tee"
    assert len(product.variants) == 30
    assert {v.currency for v in product.variants} == {"EUR"}
    assert {v.colour for v in product.variants} >= {"Black", "Pink"}
    assert {v.size for v in product.variants} == {"XSmall", "Small", "Medium", "Large", "XLarge"}
    assert all(v.price_cents > 0 for v in product.variants)


# -- a whole collection --------------------------------------------------------

class Response:
    def __init__(self, content):
        self.content = content


class FakeClient:
    """Serves the sitemap files the scraper reads over HTTP; pages go through the browser."""

    def __init__(self, files, disallowed=()):
        self.files = files
        self.disallowed = set(disallowed)
        self.requests = []

    def allowed(self, url):
        return url not in self.disallowed

    def get(self, url, params=None):
        self.requests.append(url)
        return Response(self.files[url])


class FakeBrowser:
    """Serves rendered pages by URL; a page may be HTML, a RenderedPage, or an exception."""

    def __init__(self, pages):
        self.pages = pages
        self.loaded = []
        self.hosts = None

    def factory(self, client, hosts):
        self.hosts = hosts

        @contextmanager
        def opened():
            yield self
        return opened()

    def load(self, url):
        self.loaded.append(url)
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        if isinstance(page, RenderedPage):
            return page
        return RenderedPage(url=url, html=page, captured=[])


def good_page(pid):
    return page(jsonld(pid=pid), theme([variant()]))


def store(page_urls, pages, children=None, disallowed=()):
    children = children or [f"{BASE}/sitemap_products_1.xml"]
    index = "<sitemapindex>" + "".join(f"<sitemap><loc>{u}</loc></sitemap>" for u in children) + "</sitemapindex>"
    urlset = "<urlset>" + "".join(f"<url><loc>{u}</loc></url>" for u in page_urls) + "</urlset>"
    files = {f"{BASE}/sitemap.xml": index.encode(),
             f"{BASE}/sitemap_products_1.xml": urlset.encode()}
    return FakeClient(files, disallowed=disallowed), FakeBrowser(pages)


def scraper(browser, **kw):
    return ShopifyPagesScraper(source="youngla", base_url=BASE + "/", currency="EUR",
                               browser_factory=browser.factory, **kw)


def product_url(handle):
    return f"{BASE}/products/{handle}"


def test_reads_only_product_pages_from_this_store():
    a, b = product_url("a"), product_url("b")
    collection = f"{BASE}/collections/women"
    elsewhere = "https://www.example.com/products/fake"
    client, browser = store([a, collection, elsewhere, b, a], {a: good_page("1"), b: good_page("2")})

    result = scraper(browser).fetch(client)

    assert [p.external_id for p in result.products] == ["1", "2"]
    assert browser.hosts == frozenset({"eu.youngla.com"})          # the page host, nothing else
    assert collection not in browser.loaded and elsewhere not in browser.loaded
    assert browser.loaded.count(a) == 1


def test_locale_sitemap_and_locale_pages_are_ignored():
    a = product_url("a")
    german_page = f"{BASE}/de/products/a"
    client, browser = store([a], {a: good_page("1")},
                            children=[f"{BASE}/sitemap_products_1.xml", f"{BASE}/de/sitemap_products_1.xml"])
    client.files[f"{BASE}/de/sitemap_products_1.xml"] = (
        f"<urlset><url><loc>{german_page}</loc></url></urlset>".encode())

    result = scraper(browser).fetch(client)

    assert [p.external_id for p in result.products] == ["1"]
    assert f"{BASE}/de/sitemap_products_1.xml" not in client.requests
    assert german_page not in browser.loaded


def test_a_gone_page_is_skipped_without_counting_as_a_failure():
    a, b = product_url("a"), product_url("b")
    client, browser = store([a, b], {a: PageGoneError(f"{a} answered HTTP 404"), b: good_page("2")})

    result = scraper(browser).fetch(client)

    assert [p.external_id for p in result.products] == ["2"]
    assert len(result.skipped) == 1 and "gone" in result.skipped[0]


def test_a_few_failed_pages_are_skipped():
    urls = [product_url(c) for c in "abcde"]
    pages = {u: good_page(str(n)) for n, u in enumerate(urls, start=1)}
    pages[urls[1]] = FetchError("network error")
    pages[urls[2]] = "<html>no data</html>"

    client, browser = store(urls, pages)
    result = scraper(browser).fetch(client)

    assert [p.external_id for p in result.products] == ["1", "4", "5"]
    assert len(result.skipped) == 2


def test_too_many_failed_pages_save_nothing():
    urls = [product_url(f"p{n}") for n in range(40)]
    pages = {u: good_page(str(n)) for n, u in enumerate(urls)}
    for u in urls[:12]:
        pages[u] = FetchError("network error")

    client, browser = store(urls, pages)
    with pytest.raises(FetchError, match="12 of 40"):
        scraper(browser).fetch(client)


def test_blocked_site_stops_the_whole_collection():
    a, b = product_url("a"), product_url("b")
    client, browser = store([a, b], {a: BlockedError("403"), b: good_page("2")})

    with pytest.raises(BlockedError):
        scraper(browser).fetch(client)
    assert b not in browser.loaded


def test_a_page_in_another_currency_saves_nothing():
    a = product_url("a")
    html = page(jsonld(offers=[offer(currency="USD")]), theme([variant()]))
    client, browser = store([a], {a: html})
    with pytest.raises(FetchError, match="USD"):
        scraper(browser).fetch(client)


def test_empty_sitemap_is_an_error():
    client, browser = store([], {})
    with pytest.raises(FetchError, match="lists no product"):
        scraper(browser).fetch(client)
