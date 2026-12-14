import json

import pytest

from roupadetreino.classify import ProductFilter
from roupadetreino.http import BlockedError, FetchError
from roupadetreino.sources.gymshark import GymsharkScraper, parse_page

BASE = "https://eu.gymshark.com"


def product_data(pid="1", title="Storm Seamless T-Shirt", *, colour="Grey",
                 division="apparel", category="ss tops", subcategory="t-shirt",
                 gender=("m",), compare_at=None, currency="EUR", sizes=None, media=("a.jpg",)):
    sizes = sizes if sizes is not None else [
        {"id": "s-xs", "size": "xs", "price": 40, "inStock": True},
        {"id": "s-s", "size": "s", "price": 40, "inStock": False},
    ]
    product = {
        "id": pid, "title": title, "colour": colour, "gender": list(gender),
        "division": division, "category": category, "subcategory": subcategory,
        "compareAtPrice": compare_at,
        "availableSizes": [dict(s) for s in sizes],
        "featuredMedia": {"src": f"https://cdn.shopify.com/{media[0]}"} if media else None,
        "media": [{"src": f"https://cdn.shopify.com/{u}"} for u in media],
    }
    variants = [{"id": pid, "currencyCode": currency}]
    return {"product": product, "variants": variants}


def page(data):
    blob = {"props": {"pageProps": {"productData": data}}}
    return (f'<html><body><script id="__NEXT_DATA__" type="application/json">'
            f'{json.dumps(blob)}</script></body></html>')


def product_page(pid, **kw):
    return page(product_data(pid, **kw))


class Response:
    def __init__(self, content):
        self.content = content


class FakeClient:
    """Serves sitemaps (get) and pages (get_text) by URL; a page may be an exception."""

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
        result = self.pages[url]
        if isinstance(result, Exception):
            raise result
        return result if isinstance(result, tuple) else (result, url)


def scraper(**kw):
    return GymsharkScraper(source="gymshark", base_url=BASE + "/", currency="EUR", **kw)


def store(page_urls, pages, children=None, **kw):
    children = children or [f"{BASE}/sitemap_products_1.xml"]
    index = "<sitemapindex>" + "".join(f"<sitemap><loc>{u}</loc></sitemap>" for u in children) + "</sitemapindex>"
    urlset = "<urlset>" + "".join(f"<url><loc>{u}</loc></url>" for u in page_urls) + "</urlset>"
    files = {f"{BASE}/sitemap.xml": index.encode(),
             f"{BASE}/sitemap_products_1.xml": urlset.encode()}
    return FakeClient(files, pages, **kw)


def product_url(handle):
    return f"{BASE}/products/{handle}"


# -- one page -------------------------------------------------------------------

def test_parses_a_product_on_sale():
    url = f"{BASE}/products/storm-seamless-t-shirt?variant=123"
    product = parse_page(product_page("15436460720506", compare_at=55), url, "gymshark")

    assert product.external_id == "15436460720506"
    assert product.name == "Storm Seamless T-Shirt"
    assert product.category == "apparel:ss tops:t-shirt"
    assert product.gender == "men"
    assert product.url == f"{BASE}/products/storm-seamless-t-shirt"   # query dropped
    xs, s = product.variants
    assert (xs.external_id, xs.size, xs.colour, xs.currency) == ("s-xs", "xs", "Grey", "EUR")
    assert (xs.price_cents, xs.compare_at_cents, xs.in_stock) == (4000, 5500, True)
    assert (s.size, s.in_stock, s.compare_at_cents) == ("s", False, 5500)
    assert [(i.url, i.position) for i in product.images] == [("https://cdn.shopify.com/a.jpg", 1)]


def test_single_size_accessory_is_unisex():
    data = product_data("acc1", title="Matte Metal Shaker", colour="Black",
                         division="accessories", category="bottles", subcategory="shaker",
                         gender=("m", "f"),
                         sizes=[{"id": "os1", "size": "default title", "price": 30, "inStock": True}])
    product = parse_page(page(data), product_url("shaker"), "gymshark")

    assert product.category == "accessories:bottles:shaker"
    assert product.gender == "unisex"
    (variant,) = product.variants
    assert (variant.size, variant.price_cents, variant.compare_at_cents) == (None, 3000, None)


def test_decimal_price_stays_exact():
    data = product_data(sizes=[{"id": "x", "size": "m", "price": 19.99, "inStock": True}])
    (variant,) = parse_page(page(data), product_url("p"), "gymshark").variants
    assert variant.price_cents == 1999


def test_was_price_not_above_the_price_is_not_a_discount():
    data = product_data(compare_at=40,            # equal to the price
                         sizes=[{"id": "x", "size": "m", "price": 40, "inStock": True}])
    (variant,) = parse_page(page(data), product_url("p"), "gymshark").variants
    assert variant.compare_at_cents is None


def test_gift_card_keeps_its_title_as_category_and_config_excludes_it():
    data = product_data("gc", title="eGift Card", colour="eGift Card",
                        division=None, category=None, subcategory=None, gender=("m", "f"),
                        sizes=[{"id": "gc10", "size": "10.00", "price": 10, "inStock": True}])
    product = parse_page(page(data), product_url("gift-card"), "gymshark")

    assert product.category == "eGift Card"
    assert ProductFilter(exclude_categories=("eGift Card", "Gift Card")).keep(product) is False


def test_gender_falls_back_to_the_name_when_unstated():
    data = product_data(title="Ruched Sports Bra", gender=(),
                        division=None, category=None, subcategory=None)
    product = parse_page(page(data), product_url("bra"), "gymshark")
    assert product.gender == "women"


def test_page_without_product_data_is_an_error():
    with pytest.raises(ValueError, match="__NEXT_DATA__"):
        parse_page("<html><body>no data</body></html>", product_url("x"), "gymshark")


def test_product_without_a_currency_is_an_error():
    data = product_data()
    data["variants"] = [{"id": "1"}]              # no currencyCode
    with pytest.raises(ValueError, match="currency"):
        parse_page(page(data), product_url("x"), "gymshark")


# -- a whole collection ------------------------------------------------------------

def test_reads_only_product_pages_from_this_store():
    good1, good2 = product_url("a"), product_url("b")
    collection = f"{BASE}/collections/mens"
    elsewhere = "https://www.example.com/products/fake"
    client = store([good1, collection, elsewhere, good2, good1],
                   {good1: product_page("1"), good2: product_page("2")})

    result = scraper().fetch(client)

    assert [p.external_id for p in result.products] == ["1", "2"]
    assert collection not in client.requests and elsewhere not in client.requests
    assert client.requests.count(good1) == 1


def test_other_locale_sitemap_is_ignored():
    good = product_url("a")
    spanish = product_url("spanish-only")
    client = store([good], {good: product_page("1")},
                   children=[f"{BASE}/sitemap_products_1.xml", f"{BASE}/es-ES/sitemap_products_1.xml"])
    client.files[f"{BASE}/es-ES/sitemap_products_1.xml"] = (
        f"<urlset><url><loc>{spanish}</loc></url></urlset>".encode())

    result = scraper().fetch(client)

    assert [p.external_id for p in result.products] == ["1"]
    assert f"{BASE}/es-ES/sitemap_products_1.xml" not in client.requests
    assert spanish not in client.requests


def test_robots_disallowed_page_is_not_requested():
    a, b = product_url("a"), product_url("b")
    client = store([a, b], {a: product_page("1")}, disallowed=[b])

    result = scraper().fetch(client)

    assert b not in client.requests
    assert [p.external_id for p in result.products] == ["1"]


def test_a_few_failed_pages_are_skipped():
    urls = [product_url(c) for c in "abcde"]
    pages = {u: product_page(str(n)) for n, u in enumerate(urls, start=1)}
    pages[urls[1]] = FetchError("HTTP 404")
    pages[urls[2]] = "<html>no data</html>"

    result = scraper().fetch(store(urls, pages))

    assert [p.external_id for p in result.products] == ["1", "4", "5"]
    assert len(result.skipped) == 2


def test_too_many_failed_pages_save_nothing():
    urls = [product_url(f"p{n}") for n in range(40)]
    pages = {u: product_page(str(n)) for n, u in enumerate(urls)}
    for u in urls[:12]:
        pages[u] = FetchError("HTTP 500")

    with pytest.raises(FetchError, match="12 of 40"):
        scraper().fetch(store(urls, pages))


def test_a_broken_site_is_given_up_early():
    urls = [product_url(f"p{n}") for n in range(100)]
    client = store(urls, {u: "<html>new site</html>" for u in urls})

    with pytest.raises(FetchError, match="site has probably changed"):
        scraper().fetch(client)
    assert len(client.requests) < 40


def test_blocked_site_stops_the_whole_collection():
    a, b = product_url("a"), product_url("b")
    client = store([a, b], {a: BlockedError("403"), b: product_page("2")})

    with pytest.raises(BlockedError):
        scraper().fetch(client)
    assert b not in client.requests


def test_wrong_currency_saves_nothing():
    a = product_url("a")
    client = store([a], {a: product_page("1", currency="GBP")})
    with pytest.raises(FetchError, match="GBP"):
        scraper().fetch(client)


def test_empty_sitemap_is_an_error():
    with pytest.raises(FetchError, match="lists no product"):
        scraper().fetch(store([], {}))
