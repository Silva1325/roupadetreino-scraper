import gzip
import json
from contextlib import contextmanager

import pytest

from roupadetreino.browser import PageGoneError, RenderedPage
from roupadetreino.http import BlockedError, FetchError
from roupadetreino.sources.prozis import ProzisScraper, parse_page

from .conftest import FIXTURES

BASE = "https://www.prozis.com/pt/pt"
SITEMAP = "https://prozis.com/pt/pt/sitemap_products.gz"


# -- building a product page ---------------------------------------------------

def offer(price="30", currency="EUR", availability="InStock", strikethrough="59.99"):
    o = {"@type": "Offer", "price": price, "priceCurrency": currency,
         "availability": f"https://schema.org/{availability}"}
    if strikethrough is not None:
        o["priceSpecification"] = [{
            "@type": "UnitPriceSpecification",
            "priceType": "https://schema.org/StrikethroughPrice",
            "price": strikethrough, "priceCurrency": currency,
        }]
    return o


def product_node(name="Leggings MuseFit", sku="MOD00/185", offers=None,
                 image=("https://static.prozis.com/a.jpg",), color=None):
    node = {"@context": "https://schema.org", "@type": "Product", "name": name, "sku": sku,
            "image": list(image), "brand": {"@type": "Brand", "name": "Prozis"},
            "offers": offers if offers is not None else offer()}
    if color:
        node["color"] = color
    return node


def breadcrumb(*names):
    """A BreadcrumbList; the last name is the product itself."""
    elements = [
        {"@type": "ListItem", "position": i,
         "item": {"@id": f"https://www.prozis.com/pt/pt/x/{i}", "name": name}}
        for i, name in enumerate(names, start=1)
    ]
    return {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": elements}


def ld_block(node, cdata=True):
    body = f"/*<![CDATA[*/{json.dumps(node)}/*]]>*/" if cdata else json.dumps(node)
    return f'<script type="application/ld+json">{body}</script>'


def page(node, crumbs=None):
    blocks = (ld_block(crumbs) if crumbs is not None else "") + ld_block(node)
    return f"<html><body>{blocks}</body></html>"


# -- one page ------------------------------------------------------------------

def test_parses_name_id_price_currency_stock_and_was_price():
    crumbs = breadcrumb("Vestuário Feminino", "Leggings", "Cintura Média", "Leggings MuseFit")
    product = parse_page(page(product_node(sku="MOD00/185", color="Preto"), crumbs),
                         f"{BASE}/prozis/leggings-musefit-preto?x=1", "prozis")

    assert product.external_id == "MOD00/185"
    assert product.name == "Leggings MuseFit"
    assert product.url == f"{BASE}/prozis/leggings-musefit-preto"      # query dropped
    assert product.category == "Vestuário Feminino:Leggings:Cintura Média"   # product crumb dropped
    assert product.gender == "women"                                  # from "Feminino"
    (v,) = product.variants
    assert (v.price_cents, v.compare_at_cents, v.currency) == (3000, 5999, "EUR")
    assert (v.in_stock, v.size, v.colour) == (True, None, "Preto")
    assert [i.url for i in product.images] == ["https://static.prozis.com/a.jpg"]


def test_the_cdata_wrapper_is_stripped_before_parsing():
    # Without stripping /*<![CDATA[*/ ... /*]]>*/ the JSON would not parse.
    product = parse_page(page(product_node(sku="S1"), breadcrumb("Vestuário", "P")), f"{BASE}/prozis/s1", "prozis")
    assert product.external_id == "S1"


def test_out_of_stock_without_a_was_price():
    node = product_node(sku="S2", offers=offer(availability="OutOfStock", strikethrough=None))
    (v,) = parse_page(page(node, breadcrumb("Vestuário", "P")), f"{BASE}/prozis/s2", "prozis").variants
    assert v.in_stock is False and v.compare_at_cents is None


def test_a_was_price_not_above_the_price_is_not_a_discount():
    node = product_node(sku="S3", offers=offer(price="30", strikethrough="30"))
    (v,) = parse_page(page(node, breadcrumb("Vestuário", "P")), f"{BASE}/prozis/s3", "prozis").variants
    assert v.compare_at_cents is None


def test_gender_men_from_the_breadcrumb():
    crumbs = breadcrumb("Vestuário Masculino", "T-shirts", "A T-shirt")
    product = parse_page(page(product_node(sku="S4"), crumbs), f"{BASE}/prozis/s4", "prozis")
    assert product.gender == "men" and product.category.startswith("Vestuário Masculino")


def test_category_drops_a_leading_home_crumb():
    crumbs = breadcrumb("Início", "Vestuário Feminino", "Leggings", "The product")
    product = parse_page(page(product_node(sku="S5"), crumbs), f"{BASE}/prozis/s5", "prozis")
    assert product.category == "Vestuário Feminino:Leggings"


def test_an_aggregate_offer_is_read():
    offers = {"@type": "AggregateOffer", "priceCurrency": "EUR",
              "offers": [offer(price="25", strikethrough=None)]}
    node = product_node(sku="S6", offers=offers)
    (v,) = parse_page(page(node, breadcrumb("Vestuário", "P")), f"{BASE}/prozis/s6", "prozis").variants
    assert (v.price_cents, v.currency) == (2500, "EUR")


def test_price_stays_exact_from_a_string():
    node = product_node(sku="S7", offers=offer(price="19.99", strikethrough=None))
    (v,) = parse_page(page(node, breadcrumb("Vestuário", "P")), f"{BASE}/prozis/s7", "prozis").variants
    assert v.price_cents == 1999


def test_page_without_product_data_is_an_error():
    with pytest.raises(ValueError, match="no schema.org product data"):
        parse_page("<html><body>nada</body></html>", f"{BASE}/prozis/x", "prozis")


def test_page_with_an_invalid_currency_is_an_error():
    node = product_node(sku="S8", offers={"@type": "Offer", "price": "10",
                                          "availability": "https://schema.org/InStock"})
    with pytest.raises(ValueError, match="no valid currency"):
        parse_page(page(node, breadcrumb("Vestuário", "P")), f"{BASE}/prozis/s8", "prozis")


def test_the_real_prozis_page_parses():
    html = (FIXTURES / "prozis_product.html").read_text(encoding="utf-8")
    product = parse_page(html, f"{BASE}/prozis/leggings-de-cintura-media-musefit-preto", "prozis")

    assert product.external_id == "MOD00/18511700450092"
    assert product.name == "Leggings de Cintura Média MuseFit"
    assert product.category == "Vestuário Feminino:Leggings:Cintura Média"
    assert product.gender == "women"
    (v,) = product.variants
    assert (v.price_cents, v.compare_at_cents, v.currency, v.in_stock) == (3000, 5999, "EUR", True)
    assert v.colour == "Preto"
    assert product.images and product.images[0].url.startswith("https://")


# -- a whole collection --------------------------------------------------------

HOST = "www.prozis.com"


def listing(slugs):
    """A category listing page like Prozis serves: products embedded as JSON, slashes escaped."""
    items = ",".join('{"product":{"url":"\\/pt\\/pt\\/prozis\\/%s"}}' % s for s in slugs)
    return ('<html><body><script>var d={"results":[' + items + ']}</script></body></html>').encode()


def wlist(page):  return f"https://{HOST}/pt/pt/vestuario-feminino/list?page={page}"
def mlist(page):  return f"https://{HOST}/pt/pt/vestuario-masculino/list?page={page}"
def mbare(page):  return f"https://{HOST}/pt/pt/vestuario-masculino?page={page}"


def gz(urls):
    xml = "<urlset>" + "".join(f"<url><loc>{u}</loc></url>" for u in urls) + "</urlset>"
    return gzip.compress(xml.encode())


def product_url(slug):
    return f"{BASE}/prozis/{slug}"


def good_page(slug):
    return page(product_node(sku=slug, name=f"P{slug}"), breadcrumb("Vestuário Feminino", "Leggings", f"P{slug}"))


class FakeClient:
    def __init__(self, disallowed=()):
        self.disallowed = tuple(disallowed)

    def allowed(self, url):
        return not any(bit in url for bit in self.disallowed)


class FakeBrowser:
    """Serves listing pages and the gz sitemap through fetch(); product pages through load()."""

    def __init__(self, fetches, pages):
        self.fetches = fetches
        self.pages = pages
        self.fetched = []
        self.loaded = []
        self.hosts = None
        self.seed_robots = None

    def factory(self, client, hosts, seed_robots=False):
        self.hosts = hosts
        self.seed_robots = seed_robots

        @contextmanager
        def opened():
            yield self
        return opened()

    def fetch(self, url):
        self.fetched.append(url)
        data = self.fetches.get(url, listing([]))      # an undefined listing page = empty (past the end)
        if isinstance(data, Exception):
            raise data
        return data

    def load(self, url):
        self.loaded.append(url)
        page_html = self.pages[url]
        if isinstance(page_html, Exception):
            raise page_html
        if isinstance(page_html, RenderedPage):
            return page_html
        return RenderedPage(url=url, html=page_html, captured=[])


def scraper(browser, **kw):
    kw.setdefault("min_clothing", 1)
    return ProzisScraper(source="prozis", base_url=BASE, currency="EUR",
                         browser_factory=browser.factory, **kw)


def test_reads_clothing_from_the_two_category_listings():
    fetches = {
        wlist(1): listing(["a", "b"]),          # women list at /list
        mlist(1): PageGoneError("404"),          # men has no /list ...
        mbare(1): listing(["c"]),                # ... it lists at the bare path
    }
    pages = {product_url(s): good_page(s) for s in ("a", "b", "c")}
    client, browser = FakeClient(), FakeBrowser(fetches, pages)

    result = scraper(browser).fetch(client)

    assert sorted(p.external_id for p in result.products) == ["a", "b", "c"]
    assert browser.seed_robots is True                          # robots read through the browser
    assert browser.hosts == frozenset({"www.prozis.com", "prozis.com"})
    assert SITEMAP not in browser.fetched                       # listings used, not the sitemap
    assert mlist(1) in browser.fetched and mbare(1) in browser.fetched   # /list 404 -> bare path
    assert set(browser.loaded) == {product_url(s) for s in ("a", "b", "c")}


def test_listing_pagination_stops_at_the_first_empty_page():
    fetches = {wlist(1): listing(["a", "b"]), wlist(2): listing(["c"]), wlist(3): listing([])}
    pages = {product_url(s): good_page(s) for s in ("a", "b", "c")}
    client, browser = FakeClient(), FakeBrowser(fetches, pages)

    result = scraper(browser).fetch(client)

    assert sorted(p.external_id for p in result.products) == ["a", "b", "c"]
    assert wlist(2) in browser.fetched and wlist(3) in browser.fetched
    assert wlist(4) not in browser.fetched                      # stopped at the empty page


def test_falls_back_to_the_sitemap_when_the_listings_are_disallowed():
    a, b = product_url("a"), product_url("b")
    fetches = {SITEMAP: gz([a, b])}
    pages = {a: good_page("a"), b: good_page("b")}
    client, browser = FakeClient(disallowed=["vestuario-"]), FakeBrowser(fetches, pages)

    result = scraper(browser, min_clothing=50).fetch(client)

    assert sorted(p.external_id for p in result.products) == ["a", "b"]
    assert SITEMAP in browser.fetched


def test_falls_back_to_the_sitemap_when_the_crawl_finds_too_few():
    a, b, c = product_url("a"), product_url("b"), product_url("c")
    fetches = {wlist(1): listing(["a"]), SITEMAP: gz([a, b, c])}
    pages = {a: good_page("a"), b: good_page("b"), c: good_page("c")}
    client, browser = FakeClient(), FakeBrowser(fetches, pages)

    result = scraper(browser, min_clothing=3).fetch(client)

    assert sorted(p.external_id for p in result.products) == ["a", "b", "c"]
    assert SITEMAP in browser.fetched


def test_a_gone_product_page_is_skipped_without_counting_as_a_failure():
    fetches = {wlist(1): listing(["a", "b"])}
    pages = {product_url("a"): PageGoneError("answered HTTP 404"), product_url("b"): good_page("b")}
    client, browser = FakeClient(), FakeBrowser(fetches, pages)

    result = scraper(browser).fetch(client)

    assert [p.external_id for p in result.products] == ["b"]
    assert len(result.skipped) == 1 and "gone" in result.skipped[0]


def test_a_few_failed_product_pages_are_skipped():
    slugs = list("abcde")
    pages = {product_url(s): good_page(s) for s in slugs}
    pages[product_url("b")] = FetchError("browser error")
    pages[product_url("c")] = "<html>no data</html>"
    client, browser = FakeClient(), FakeBrowser({wlist(1): listing(slugs)}, pages)

    result = scraper(browser).fetch(client)

    assert sorted(p.external_id for p in result.products) == ["a", "d", "e"]
    assert len(result.skipped) == 2


def test_too_many_failed_product_pages_save_nothing():
    slugs = [f"p{n}" for n in range(40)]
    pages = {product_url(s): good_page(s) for s in slugs}
    for s in slugs[:12]:
        pages[product_url(s)] = FetchError("browser error")
    client, browser = FakeClient(), FakeBrowser({wlist(1): listing(slugs)}, pages)

    with pytest.raises(FetchError, match="12 of 40"):
        scraper(browser).fetch(client)


def test_a_blocked_product_page_stops_the_whole_collection():
    fetches = {wlist(1): listing(["a", "b"])}
    pages = {product_url("a"): BlockedError("403"), product_url("b"): good_page("b")}
    client, browser = FakeClient(), FakeBrowser(fetches, pages)

    with pytest.raises(BlockedError):
        scraper(browser).fetch(client)
    assert product_url("b") not in browser.loaded


def test_a_robots_disallowed_product_page_is_skipped():
    fetches = {wlist(1): listing(["a", "b"])}
    pages = {product_url("b"): good_page("b")}
    client, browser = FakeClient(disallowed=["/prozis/a"]), FakeBrowser(fetches, pages)

    result = scraper(browser).fetch(client)

    assert [p.external_id for p in result.products] == ["b"]
    assert product_url("a") not in browser.loaded
    assert any("disallows" in note for note in result.skipped)


def test_a_product_in_another_currency_saves_nothing():
    node = product_node(sku="a", offers=offer(currency="USD", strikethrough=None))
    pages = {product_url("a"): page(node, breadcrumb("Vestuário", "P"))}
    client, browser = FakeClient(), FakeBrowser({wlist(1): listing(["a"])}, pages)

    with pytest.raises(FetchError, match="USD"):
        scraper(browser).fetch(client)


def test_no_products_anywhere_is_an_error():
    client, browser = FakeClient(), FakeBrowser({}, {})
    with pytest.raises(FetchError, match="no product page"):
        scraper(browser).fetch(client)


def test_more_products_than_max_is_an_error():
    slugs = [f"p{n}" for n in range(5)]
    pages = {product_url(s): good_page(s) for s in slugs}
    client, browser = FakeClient(), FakeBrowser({wlist(1): listing(slugs)}, pages)
    with pytest.raises(FetchError, match="above max_products"):
        scraper(browser, max_products=3).fetch(client)
