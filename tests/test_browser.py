"""PoliteBrowser rules that need no real browser: what a page may load and how statuses are read."""

import re
import sys
from decimal import Decimal
from types import SimpleNamespace

import pytest

from roupadetreino.browser import PageGoneError, PoliteBrowser, ProductNotFoundError
from roupadetreino.http import BlockedError, FetchError

from .test_http import FakeResponse, client


class FakeRoute:
    def __init__(self, url, resource_type="fetch"):
        self.request = SimpleNamespace(url=url, resource_type=resource_type)
        self.outcome = None

    def abort(self):
        self.outcome = "aborted"

    def continue_(self):
        self.outcome = "sent"


def browser(robots=False, responses=()):
    c, session, _ = client(list(responses), robots=robots)
    return PoliteBrowser(c, {"www.shop.example.com", "api.example.com"}), c, session


@pytest.mark.parametrize("url, kind, outcome", [
    ("https://www.shop.example.com/_next/static/main.js", "script", "sent"),
    ("https://api.example.com/api/products/1", "fetch", "sent"),
    ("https://tracker.example.net/collect", "fetch", "aborted"),        # not an allowed host
    ("http://www.shop.example.com/x.js", "script", "aborted"),          # not https
    ("https://www.shop.example.com/photo.jpg", "image", "aborted"),     # images, fonts, css: never
    ("https://www.shop.example.com/font.woff2", "font", "aborted"),
    ("https://www.shop.example.com/site.css", "stylesheet", "aborted"),
])
def test_page_may_only_load_what_it_needs(url, kind, outcome):
    b, _, _ = browser()
    route = FakeRoute(url, kind)
    b._route(route)
    assert route.outcome == outcome


def test_robots_txt_also_applies_to_what_the_page_loads():
    robots = FakeResponse(body="User-agent: *\nDisallow: /private/\n")
    b, _, _ = browser(robots=True, responses=[robots])
    blocked, fine = FakeRoute("https://www.shop.example.com/private/x"), FakeRoute("https://www.shop.example.com/ok")
    b._route(blocked)
    b._route(fine)
    assert (blocked.outcome, fine.outcome) == ("aborted", "sent")


def test_a_stopped_site_gets_nothing_more_from_the_browser():
    b, c, _ = browser()
    with pytest.raises(BlockedError):
        b._check_status("www.shop.example.com", "https://www.shop.example.com/p/1", 403)
    route = FakeRoute("https://www.shop.example.com/_next/static/main.js", "script")
    b._route(route)
    assert route.outcome == "aborted"
    with pytest.raises(BlockedError):
        c.check("https://www.shop.example.com/p/2")


@pytest.mark.parametrize("status, error", [(401, BlockedError), (429, BlockedError),
                                           (404, PageGoneError), (410, PageGoneError), (500, FetchError)])
def test_page_status(status, error):
    b, _, _ = browser()
    with pytest.raises(error):
        b._check_status("www.shop.example.com", "https://www.shop.example.com/p/1", status)


def test_page_status_ok():
    b, _, _ = browser()
    b._check_status("www.shop.example.com", "https://www.shop.example.com/p/1", 200)


def test_only_matching_data_calls_are_kept():
    b, _, _ = browser()
    b._capture = re.compile(r"/products/\d+$")
    for url in ("https://api.example.com/api/products/1", "https://api.example.com/api/products",
                "https://api.example.com/api/products/1?x=1"):
        b._on_response(SimpleNamespace(url=url))
    assert [r.url for r in b._responses] == ["https://api.example.com/api/products/1",
                                             "https://api.example.com/api/products/1?x=1"]


def test_missing_playwright_says_how_to_install_it(monkeypatch):
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    b, _, _ = browser()
    with pytest.raises(FetchError, match="playwright install chromium"):
        b.__enter__()


def test_render_outside_with_block_is_a_bug():
    b, _, _ = browser()
    with pytest.raises(RuntimeError):
        b.render("https://www.shop.example.com/p/1", re.compile("x"))


class Gone(Exception):
    pass


class FakeCall:
    def __init__(self, url, status=200, body='{"product": {"product": "1"}}'):
        self.url, self.status, self.ok, self.body = url, status, status < 400, body

    def text(self):
        if self.body is None:
            raise Gone("No resource with given identifier found")
        return self.body


def test_collect_skips_answers_whose_body_is_gone():
    b, _, _ = browser()
    b._responses = [FakeCall("https://api.example.com/products/9", body=None),   # late, from the previous page
                    FakeCall("https://api.example.com/products/1", status=500),
                    FakeCall("https://api.example.com/products/1", body='{"product": {"price": 1.5}}')]
    assert b._collect("https://www.shop.example.com/p/1", Gone) == [{"product": {"price": Decimal("1.5")}}]


def test_collect_reports_a_product_not_found_in_this_market(monkeypatch):
    monkeypatch.setattr("roupadetreino.browser.NOT_FOUND_GRACE_SECONDS", 0)
    b, _, _ = browser()
    b._page = SimpleNamespace(wait_for_timeout=lambda ms: None)
    b._responses = [FakeCall("https://api.example.com/products/1", status=404, body='{"errors":{"product":"not found"}}')]
    with pytest.raises(ProductNotFoundError, match="not sold in this market"):
        b._collect("https://www.shop.example.com/p/1", Gone)


def test_collect_uses_a_late_success_even_after_a_404():
    # A related product's call 404s, then the real product's call succeeds.
    b, _, _ = browser()
    b._page = SimpleNamespace(wait_for_timeout=lambda ms: None)
    b._responses = [FakeCall("https://api.example.com/products/9", status=404, body=None),
                    FakeCall("https://api.example.com/products/1", body='{"product": {"price": 2.5}}')]
    assert b._collect("https://www.shop.example.com/p/1", Gone) == [{"product": {"price": Decimal("2.5")}}]


def test_collect_stops_the_api_host_when_it_refuses():
    b, c, _ = browser()
    b._responses = [FakeCall("https://api.example.com/products/1", status=403)]
    with pytest.raises(BlockedError):
        b._collect("https://www.shop.example.com/p/1", Gone)
    with pytest.raises(BlockedError):
        c.check("https://api.example.com/products/2")


# -- reading robots.txt and raw bytes through the browser (seed_robots / fetch) --

class FakeGoto:
    def __init__(self, status, body=""):
        self.status = status
        self._body = body

    def text(self):
        return self._body


class FakeSeedPage:
    def __init__(self, responses):
        self.responses = responses
        self.visited = []

    def goto(self, url, wait_until=None):
        self.visited.append(url)
        return self.responses[url]


class FakeBody:
    def __init__(self, status, body=b""):
        self.status = status
        self._body = body

    def body(self):
        return self._body


class FakeRequestApi:
    def __init__(self, responses):
        self.responses = responses
        self.requested = []

    def get(self, url, timeout=None):
        self.requested.append(url)
        return self.responses[url]


def test_seed_robots_reads_rules_through_the_browser_not_the_client():
    c, session, _ = client([], robots=True)
    b = PoliteBrowser(c, {"www.prozis.com"}, seed_robots=True)
    b._page = FakeSeedPage({
        "https://www.prozis.com/robots.txt": FakeGoto(200, "User-agent: *\nDisallow: /account/\n"),
    })
    b._seed_robots()
    assert c.allowed("https://www.prozis.com/pt/pt/prozis/x") is True
    assert c.allowed("https://www.prozis.com/account/orders") is False
    assert session.urls == []          # the client never fetched robots.txt itself


def test_seed_robots_refused_stops_the_host():
    c, _, _ = client([], robots=True)
    b = PoliteBrowser(c, {"www.prozis.com"}, seed_robots=True)
    b._page = FakeSeedPage({"https://www.prozis.com/robots.txt": FakeGoto(403)})
    with pytest.raises(BlockedError):
        b._seed_robots()


def test_route_during_seeding_skips_the_client_check():
    # robots is on but nothing is seeded yet; without the seeding guard the
    # route would try to fetch robots.txt through the (empty) client and fail.
    b, _, _ = browser(robots=True)
    b._seeding = True
    route = FakeRoute("https://www.shop.example.com/robots.txt", "document")
    b._route(route)
    assert route.outcome == "sent"


def test_fetch_returns_raw_bytes_through_the_context():
    c, _, _ = client([], robots=False)
    b = PoliteBrowser(c, {"prozis.com"})
    url = "https://prozis.com/pt/pt/sitemap_products.gz"
    b._context = SimpleNamespace(request=FakeRequestApi({url: FakeBody(200, b"gzdata")}))
    assert b.fetch(url) == b"gzdata"


def test_fetch_that_is_rate_limited_stops_the_host():
    c, _, _ = client([], robots=False)
    b = PoliteBrowser(c, {"prozis.com"})
    b._context = SimpleNamespace(request=FakeRequestApi({"https://prozis.com/x": FakeBody(429)}))
    with pytest.raises(BlockedError):
        b.fetch("https://prozis.com/x")
    with pytest.raises(BlockedError):
        c.check("https://prozis.com/y")


def test_fetch_outside_with_block_is_a_bug():
    b, _, _ = browser()
    with pytest.raises(RuntimeError):
        b.fetch("https://www.shop.example.com/x")
