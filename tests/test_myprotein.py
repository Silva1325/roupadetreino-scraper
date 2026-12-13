import gzip
import json

import pytest

from roupadetreino.http import BlockedError, FetchError
from roupadetreino.sources import myprotein
from roupadetreino.sources.myprotein import MyProteinScraper, parse_page

from .conftest import FIXTURES

BASE = "https://www.myprotein.pt"
GROUP = (FIXTURES / "myprotein_group.html").read_text(encoding="utf-8")
SIMPLE = (FIXTURES / "myprotein_simple.html").read_text(encoding="utf-8")


def sitemap(urls, gz=True):
    body = "<urlset>" + "".join(f"<url><loc>{u}</loc></url>" for u in urls) + "</urlset>"
    data = body.encode()
    return gzip.compress(data) if gz else data


def index(sitemaps):
    body = "<sitemapindex>" + "".join(f"<sitemap><loc>{u}</loc></sitemap>" for u in sitemaps) + "</sitemapindex>"
    return gzip.compress(body.encode())


def product_page(group_id, skus, price=22.99, currency="EUR", category="Tops Desporto Homem", links=()):
    variants = [{"sku": s, "size": "M", "color": "Black",
                 "offers": {"price": price, "priceCurrency": currency,
                            "availability": "https://schema.org/InStock"}} for s in skus]
    variants += [{"url": f"{BASE}/p/{sku}"} for sku in links]
    data = {"@graph": [{"@type": "ProductGroup", "productGroupID": group_id, "name": f"Produto {group_id}",
                        "category": category, "hasVariant": variants}]}
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


class Response:
    def __init__(self, content):
        self.content = content


class FakeClient:
    """Serves sitemaps and pages by URL; a page may be (html, final_url) or an exception."""

    def __init__(self, files, pages, disallowed=()):
        self.files = files
        self.pages = pages
        self.disallowed = set(disallowed)
        self.requests = []

    def allowed(self, url):
        return url not in self.disallowed

    def get(self, url, params=None):
        self.requests.append(url)
        return Response(self.files[url])

    def get_text(self, url, params=None):
        self.requests.append(url)
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return page if isinstance(page, tuple) else (page, url)


def scraper(**kw):
    return MyProteinScraper(source="myprotein", base_url=BASE + "/", currency="EUR",
                            include_paths=("/p/sports-clothing/", "/p/sports-accessories/"), **kw)


def store(page_urls, pages, **kw):
    files = {f"{BASE}/sitemapindex-product.xml.gz": index([f"{BASE}/sitemap-product-0.xml.gz"]),
             f"{BASE}/sitemap-product-0.xml.gz": sitemap(page_urls)}
    return FakeClient(files, pages, **kw)


def clothing(n):
    return f"{BASE}/p/sports-clothing/produto-{n}/{n}/"


# -- one page -------------------------------------------------------------------

def test_parses_a_product_group():
    url = f"{BASE}/p/sports-clothing/camisola/14234223/?variation=14234225"
    product, linked = parse_page(GROUP, url, "myprotein")

    assert product.external_id == "14234223"
    assert product.name == "Camisola Curta sem Costuras & Decote Quadrado"
    assert product.category == "Tops Desporto Mulher"
    assert product.gender == "women"
    assert product.url == f"{BASE}/p/sports-clothing/camisola/14234223/"   # no ?variation
    xs, m = product.variants
    assert (xs.external_id, xs.size, xs.colour, xs.currency) == ("14234225", "XS", "Cream", "EUR")
    assert (xs.price_cents, xs.compare_at_cents, xs.in_stock) == (2299, 5699, False)
    assert (m.external_id, m.in_stock, m.compare_at_cents) == ("14234226", True, 5699)
    assert linked == {"14234233"}
    # The plain image file, not the resizing service; each image once.
    assert [(i.url, i.position, i.colour) for i in product.images] == [
        ("https://static.thcdn.com/productimg/original/14234223-a.jpg", 1, "Cream"),
        ("https://static.thcdn.com/productimg/original/14234223-main.jpg", 2, None),
    ]


def test_parses_a_single_product_and_ignores_a_was_price_equal_to_the_price():
    product, linked = parse_page(SIMPLE, f"{BASE}/p/sports-accessories/shaker/14704710/", "myprotein")

    assert product.external_id == "14704710"
    assert product.name == "Shaker Plástico Myprotein - Transparente/Preto"
    assert product.gender == "unisex"
    (variant,) = product.variants
    assert (variant.external_id, variant.price_cents, variant.compare_at_cents) == ("14704710", 499, None)
    assert linked == set()


def test_page_without_product_data_is_an_error():
    with pytest.raises(ValueError, match="no schema.org product"):
        parse_page("<html><body>Sem dados</body></html>", f"{BASE}/p/x/1/", "myprotein")


def test_variant_without_currency_is_an_error():
    page = product_page("1", ["11"]).replace('"priceCurrency": "EUR", ', "")
    with pytest.raises(ValueError, match="currency"):
        parse_page(page, f"{BASE}/p/x/1/", "myprotein")


# -- a whole collection ------------------------------------------------------------

def test_reads_only_in_scope_pages_from_this_store():
    supplement = f"{BASE}/p/sports-nutrition/whey/10/"
    elsewhere = "https://www.example.com/p/sports-clothing/fake/99/"
    client = store([clothing(1), supplement, elsewhere, clothing(2), clothing(1)],
                   {clothing(1): product_page("1", ["11"]), clothing(2): product_page("2", ["21"])})

    result = scraper().fetch(client)

    assert [p.external_id for p in result.products] == ["1", "2"]
    assert supplement not in client.requests and elsewhere not in client.requests
    assert client.requests.count(clothing(1)) == 1


def test_follows_a_linked_colour_only_when_the_sitemap_missed_it():
    hazelnut_final = f"{BASE}/p/sports-clothing/produto-3/3/"
    client = store([clothing(1), clothing(2)], {
        clothing(1): product_page("1", ["11"], links=["21", "31"]),   # 21 is in the sitemap, 31 is not
        clothing(2): product_page("2", ["21"]),
        f"{BASE}/p/31/": (product_page("3", ["31"]), hazelnut_final),
    })

    result = scraper().fetch(client)

    assert [p.external_id for p in result.products] == ["1", "2", "3"]
    assert result.products[2].url == hazelnut_final
    assert f"{BASE}/p/21/" not in client.requests


def test_linked_page_outside_include_paths_is_not_saved():
    client = store([clothing(1)], {
        clothing(1): product_page("1", ["11"], links=["91"]),
        f"{BASE}/p/91/": (product_page("9", ["91"]), f"{BASE}/p/sports-nutrition/whey/9/"),
    })

    result = scraper().fetch(client)

    assert [p.external_id for p in result.products] == ["1"]
    assert any("outside include_paths" in note for note in result.skipped)


def test_robots_disallowed_page_is_not_requested():
    client = store([clothing(1), clothing(2)], {clothing(1): product_page("1", ["11"])},
                   disallowed=[clothing(2)])

    result = scraper().fetch(client)

    assert clothing(2) not in client.requests
    assert [p.external_id for p in result.products] == ["1"]


def test_a_few_failed_pages_are_skipped():
    urls = [clothing(n) for n in range(1, 6)]
    pages = {u: product_page(str(n), [f"{n}1"]) for n, u in enumerate(urls, start=1)}
    pages[urls[1]] = FetchError("HTTP 404")
    pages[urls[2]] = "<html>sem dados</html>"

    result = scraper().fetch(store(urls, pages))

    assert [p.external_id for p in result.products] == ["1", "4", "5"]
    assert len(result.skipped) == 2


def test_too_many_failed_pages_save_nothing():
    urls = [clothing(n) for n in range(1, 41)]
    pages = {u: product_page(str(n), [f"{n}1"]) for n, u in enumerate(urls, start=1)}
    for u in urls[:12]:
        pages[u] = FetchError("HTTP 500")

    with pytest.raises(FetchError, match="12 of 40"):
        scraper().fetch(store(urls, pages))


def test_a_broken_site_is_given_up_early():
    urls = [clothing(n) for n in range(1, 101)]
    client = store(urls, {u: "<html>novo site</html>" for u in urls})

    with pytest.raises(FetchError, match="site has probably changed"):
        scraper().fetch(client)
    assert len(client.requests) < 40


def test_blocked_site_stops_the_whole_collection():
    client = store([clothing(1), clothing(2)], {clothing(1): BlockedError("403"),
                                                clothing(2): product_page("2", ["21"])})
    with pytest.raises(BlockedError):
        scraper().fetch(client)
    assert clothing(2) not in client.requests


def test_wrong_currency_saves_nothing():
    client = store([clothing(1)], {clothing(1): product_page("1", ["11"], currency="GBP")})
    with pytest.raises(FetchError, match="GBP"):
        scraper().fetch(client)


def test_empty_sitemap_is_an_error():
    with pytest.raises(FetchError, match="lists no product"):
        scraper().fetch(store([f"{BASE}/p/sports-nutrition/whey/10/"], {}))


def test_sitemap_larger_than_the_limit_is_refused(monkeypatch):
    monkeypatch.setattr(myprotein, "MAX_SITEMAP_BYTES", 1000)
    huge = [clothing(n) for n in range(200)]
    with pytest.raises(FetchError, match="larger than"):
        scraper().fetch(store(huge, {}))


def test_uncompressed_sitemap_is_read_too():
    client = store([clothing(1)], {clothing(1): product_page("1", ["11"])})
    client.files[f"{BASE}/sitemap-product-0.xml.gz"] = sitemap([clothing(1)], gz=False)
    assert [p.external_id for p in scraper().fetch(client).products] == ["1"]
