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

class FakeClient:
    def __init__(self, disallowed=()):
        self.disallowed = set(disallowed)

    def allowed(self, url):
        return url not in self.disallowed


class FakeBrowser:
    """Serves the gz sitemap through fetch() and rendered pages through load()."""

    def __init__(self, pages, sitemaps):
        self.pages = pages
        self.sitemaps = sitemaps
        self.loaded = []
        self.fetched = []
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
        data = self.sitemaps[url]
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


def gz(urls):
    xml = "<urlset>" + "".join(f"<url><loc>{u}</loc></url>" for u in urls) + "</urlset>"
    return gzip.compress(xml.encode())


def product_url(slug):
    return f"{BASE}/prozis/{slug}"


def good_page(sku):
    return page(product_node(sku=sku, name=f"P{sku}"), breadcrumb("Vestuário Feminino", "Leggings", f"P{sku}"))


def store(page_urls, pages, sitemap_urls=None, disallowed=()):
    sitemap_urls = page_urls if sitemap_urls is None else sitemap_urls
    return FakeClient(disallowed), FakeBrowser(pages, {SITEMAP: gz(sitemap_urls)})


def scraper(browser, **kw):
    return ProzisScraper(source="prozis", base_url=BASE, currency="EUR",
                         browser_factory=browser.factory, **kw)


def test_reads_product_pages_listed_in_the_sitemap():
    a, b = product_url("a"), product_url("b")
    other_host = "https://example.com/pt/pt/prozis/x"
    other_market = "https://www.prozis.com/en/en/prozis/y"     # a different country path
    client, browser = store([a, b], {a: good_page("1"), b: good_page("2")},
                            sitemap_urls=[a, other_host, other_market, b, a])

    result = scraper(browser).fetch(client)

    assert [p.external_id for p in result.products] == ["1", "2"]
    assert browser.seed_robots is True                          # robots read through the browser
    assert browser.hosts == frozenset({"www.prozis.com", "prozis.com"})
    assert browser.fetched == [SITEMAP]
    assert other_host not in browser.loaded and other_market not in browser.loaded
    assert browser.loaded.count(a) == 1                         # the duplicate is dropped


def test_robots_disallowed_pages_are_skipped():
    a, b = product_url("a"), product_url("b")
    client, browser = store([a, b], {b: good_page("2")}, disallowed={a})

    result = scraper(browser).fetch(client)

    assert [p.external_id for p in result.products] == ["2"]
    assert a not in browser.loaded
    assert any("disallows" in note for note in result.skipped)


def test_a_gone_page_is_skipped_without_counting_as_a_failure():
    a, b = product_url("a"), product_url("b")
    client, browser = store([a, b], {a: PageGoneError(f"{a} answered HTTP 404"), b: good_page("2")})

    result = scraper(browser).fetch(client)

    assert [p.external_id for p in result.products] == ["2"]
    assert len(result.skipped) == 1 and "gone" in result.skipped[0]


def test_a_few_failed_pages_are_skipped():
    urls = [product_url(c) for c in "abcde"]
    pages = {u: good_page(str(n)) for n, u in enumerate(urls, start=1)}
    pages[urls[1]] = FetchError("browser error")
    pages[urls[2]] = "<html>no data</html>"

    client, browser = store(urls, pages)
    result = scraper(browser).fetch(client)

    assert [p.external_id for p in result.products] == ["1", "4", "5"]
    assert len(result.skipped) == 2


def test_too_many_failed_pages_save_nothing():
    urls = [product_url(f"p{n}") for n in range(40)]
    pages = {u: good_page(str(n)) for n, u in enumerate(urls)}
    for u in urls[:12]:
        pages[u] = FetchError("browser error")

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
    node = product_node(sku="1", offers=offer(currency="USD", strikethrough=None))
    client, browser = store([a], {a: page(node, breadcrumb("Vestuário", "P"))})
    with pytest.raises(FetchError, match="USD"):
        scraper(browser).fetch(client)


def test_empty_sitemap_is_an_error():
    client, browser = store([], {})
    with pytest.raises(FetchError, match="lists no product"):
        scraper(browser).fetch(client)


def test_a_sitemap_above_max_products_is_an_error():
    urls = [product_url(f"p{n}") for n in range(5)]
    client, browser = store(urls, {u: good_page(str(n)) for n, u in enumerate(urls)})
    with pytest.raises(FetchError, match="above max_products"):
        scraper(browser, max_products=3).fetch(client)
