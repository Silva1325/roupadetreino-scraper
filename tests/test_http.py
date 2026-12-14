import json
from decimal import Decimal

import pytest
import requests

from roupadetreino.config import HttpSettings
from roupadetreino.http import BlockedError, FetchError, PoliteClient


class FakeResponse:
    def __init__(self, status_code=200, body="", headers=None, url="https://shop.example.com/", encoding=None):
        self.status_code = status_code
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.content = self.text.encode(encoding or "utf-8")
        self.encoding = encoding
        self.headers = headers or {}
        self.url = url

    def json(self, **kwargs):
        return json.loads(self.text, **kwargs)


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.headers = {}
        self.urls = []

    def get(self, url, params=None, timeout=None):
        self.urls.append(url)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeTime:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def clock(self):
        return self.now


def client(responses, robots=False, **overrides):
    settings = HttpSettings(user_agent="test-agent", min_delay_seconds=5, jitter_seconds=0,
                            max_retries=2, backoff_base_seconds=10, max_backoff_seconds=60,
                            respect_robots_txt=robots, **overrides)
    t = FakeTime()
    session = FakeSession(responses)
    c = PoliteClient(settings, session=session, sleep=t.sleep, clock=t.clock, jitter=lambda a, b: 0.0)
    return c, session, t


def test_waits_between_requests_to_the_same_site():
    c, _, t = client([FakeResponse(body={}), FakeResponse(body={})])
    c.get("https://shop.example.com/a")
    c.get("https://shop.example.com/b")
    assert t.sleeps == [5]


def test_json_numbers_become_decimal_not_float():
    c, _, _ = client([FakeResponse(body='{"price": 19.99}')])
    assert c.get_json("https://shop.example.com/x")["price"] == Decimal("19.99")


def test_retries_429_with_exponential_backoff():
    c, session, t = client([FakeResponse(429), FakeResponse(503), FakeResponse(body={"ok": 1})])
    assert c.get_json("https://shop.example.com/x") == {"ok": 1}
    assert len(session.urls) == 3
    assert t.sleeps == [10, 20]       # backoff covers the 5s politeness gap


def test_respects_retry_after():
    c, _, t = client([FakeResponse(429, headers={"Retry-After": "30"}), FakeResponse(body={})])
    c.get("https://shop.example.com/x")
    assert t.sleeps == [30]


def test_gives_up_when_asked_to_wait_too_long():
    c, _, _ = client([FakeResponse(429, headers={"Retry-After": "3600"})])
    with pytest.raises(FetchError, match="above the limit"):
        c.get("https://shop.example.com/x")


@pytest.mark.parametrize("status", [401, 403])
def test_stops_immediately_when_refused(status):
    c, session, _ = client([FakeResponse(status), FakeResponse(body={})])
    with pytest.raises(BlockedError):
        c.get("https://shop.example.com/x")
    assert len(session.urls) == 1     # no insisting


def test_404_is_not_retried():
    c, session, _ = client([FakeResponse(404)])
    with pytest.raises(FetchError):
        c.get("https://shop.example.com/x")
    assert len(session.urls) == 1


def test_network_errors_are_retried_then_reported():
    err = requests.ConnectionError("boom")
    c, session, _ = client([err, err, err])
    with pytest.raises(FetchError, match="network error"):
        c.get("https://shop.example.com/x")
    assert len(session.urls) == 3


def test_robots_txt_disallow_is_respected():
    robots = FakeResponse(body="User-agent: *\nDisallow: /private\n")
    c, session, _ = client([robots, FakeResponse(body={})], robots=True)
    c.get("https://shop.example.com/products.json")
    with pytest.raises(BlockedError, match="robots.txt"):
        c.get("https://shop.example.com/private/x")
    assert session.urls == ["https://shop.example.com/robots.txt", "https://shop.example.com/products.json"]


def test_missing_robots_txt_allows_everything():
    c, _, _ = client([FakeResponse(404), FakeResponse(body={})], robots=True)
    c.get("https://shop.example.com/products.json")


def test_refused_robots_txt_blocks_the_site():
    c, _, _ = client([FakeResponse(403)], robots=True)
    with pytest.raises(BlockedError):
        c.get("https://shop.example.com/products.json")


# -- 429: wait once, then stop the site for the run ---------------------------

def test_second_429_stops_the_site_for_the_rest_of_the_run():
    c, session, t = client([FakeResponse(429, headers={"Retry-After": "30"}),
                            FakeResponse(429, headers={"Retry-After": "30"}),
                            FakeResponse(body={})])
    with pytest.raises(BlockedError, match="429 again"):
        c.get("https://shop.example.com/products.json")
    assert len(session.urls) == 2            # one wait, one retry, no more
    assert t.sleeps == [30]
    with pytest.raises(BlockedError, match="no more requests this run"):
        c.get("https://shop.example.com/products.json?page=2")
    assert len(session.urls) == 2            # nothing sent to a stopped site
    other = client([FakeResponse(body={})])[0]   # a fresh run starts clean
    other.get("https://shop.example.com/products.json")


def test_stopping_one_site_does_not_stop_the_others():
    c, session, _ = client([FakeResponse(403), FakeResponse(body={})])
    with pytest.raises(BlockedError):
        c.get("https://a.example.com/x")
    c.get("https://b.example.com/x")
    assert session.urls == ["https://a.example.com/x", "https://b.example.com/x"]


def test_429_asking_too_long_a_wait_also_stops_the_site():
    c, session, _ = client([FakeResponse(429, headers={"Retry-After": "3600"})])
    with pytest.raises(BlockedError, match="above the limit"):
        c.get("https://shop.example.com/x")
    with pytest.raises(BlockedError, match="no more requests"):
        c.get("https://shop.example.com/y")
    assert len(session.urls) == 1


def test_5xx_still_gets_all_retries():
    c, session, t = client([FakeResponse(503), FakeResponse(502), FakeResponse(body={})])
    c.get("https://shop.example.com/x")
    assert len(session.urls) == 3 and t.sleeps == [10, 20]


# -- Retry-After as an HTTP date ----------------------------------------------

def test_retry_after_as_http_date_is_respected():
    c, _, t = client([FakeResponse(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:45 GMT"}),
                      FakeResponse(body={})])
    c._wall_clock = lambda: 1792567725.0 - 45          # 45 s before that date
    c.get("https://shop.example.com/x")
    assert t.sleeps == [45]


def test_unreadable_retry_after_keeps_our_own_backoff():
    c, _, t = client([FakeResponse(429, headers={"Retry-After": "soon"}), FakeResponse(body={})])
    c.get("https://shop.example.com/x")
    assert t.sleeps == [10]


# -- robots.txt ---------------------------------------------------------------

def test_rate_limited_robots_txt_blocks_the_site_instead_of_allowing_all():
    c, session, _ = client([FakeResponse(429), FakeResponse(429), FakeResponse(body={})], robots=True)
    with pytest.raises(BlockedError):
        c.get("https://shop.example.com/products.json")
    assert session.urls == ["https://shop.example.com/robots.txt"] * 2


def test_crawl_delay_from_robots_txt_is_honoured():
    robots = FakeResponse(body="User-agent: *\nCrawl-delay: 20\n")
    c, _, t = client([robots, FakeResponse(body={}), FakeResponse(body={})], robots=True)
    c.get("https://shop.example.com/a")
    c.get("https://shop.example.com/b")
    assert t.sleeps == [20, 20]              # 20 s instead of our 5 s


def test_crawl_delay_above_the_limit_stops_the_site():
    robots = FakeResponse(body="User-agent: *\nCrawl-delay: 3600\n")
    c, session, _ = client([robots, FakeResponse(body={})], robots=True)
    with pytest.raises(BlockedError, match="Crawl-delay|between requests"):
        c.get("https://shop.example.com/a")
    assert session.urls == ["https://shop.example.com/robots.txt"]


def test_robots_txt_wildcard_rules_are_respected():
    # Python's own robots parser ignores "*", so this used to be allowed.
    robots = FakeResponse(body="User-agent: *\nDisallow: /*buy=*\n")
    c, session, _ = client([robots, FakeResponse(body={})], robots=True)
    with pytest.raises(BlockedError, match="robots.txt"):
        c.get("https://shop.example.com/p/hoodie/1/?buy=1")
    c.get("https://shop.example.com/p/hoodie/1/")
    assert session.urls[-1] == "https://shop.example.com/p/hoodie/1/"


# -- text pages -----------------------------------------------------------------

def test_get_text_reads_utf8_when_no_charset_is_declared():
    page = FakeResponse(body="Plástico", headers={"Content-Type": "text/html"},
                        url="https://shop.example.com/p/final/")
    page.encoding = "ISO-8859-1"     # what requests guesses for text/html without a charset
    c, _, _ = client([page])
    text, final_url = c.get_text("https://shop.example.com/p/1")
    assert text == "Plástico"
    assert final_url == "https://shop.example.com/p/final/"


def test_get_text_uses_the_declared_charset():
    page = FakeResponse(body="Plástico", headers={"Content-Type": "text/html; charset=ISO-8859-1"},
                        encoding="ISO-8859-1")
    c, _, _ = client([page])
    assert c.get_text("https://shop.example.com/p/1")[0] == "Plástico"


def test_browser_hooks_share_the_pace_and_the_stop_list():
    c, session, t = client([FakeResponse(body={})])
    host = c.check("https://shop.example.com/p/1")
    assert host == "shop.example.com"
    c.wait_turn(host)                      # first visit: no wait
    c.mark_request(host)
    c.get("https://shop.example.com/a")    # a plain request right after a browser page waits its turn
    assert t.sleeps == [5]
    raise_me = c.refuse(host, "403 from the browser")
    assert isinstance(raise_me, BlockedError)
    with pytest.raises(BlockedError, match="no more requests"):
        c.check("https://shop.example.com/p/2")


def test_fork_has_its_own_state_but_shares_cancel():
    from roupadetreino.http import CancelledError
    c, _, _ = client([FakeResponse(200)])
    other = c.fork()
    assert other is not c and other.session is not c.session
    assert other.settings is c.settings
    c.cancel()
    with pytest.raises(CancelledError):
        other.get("https://shop.example.com/x")
    with pytest.raises(CancelledError):
        c.get("https://shop.example.com/x")


def test_fork_with_a_store_pause_changes_only_the_new_client():
    c, _, t = client([])
    fast = c.fork(min_delay_seconds=2, jitter_seconds=1)
    assert fast.settings.min_delay_seconds == 2 and fast.settings.jitter_seconds == 1
    assert c.settings.min_delay_seconds == 5
    fast.mark_request("shop.example.com")
    fast.wait_turn("shop.example.com")
    assert t.sleeps == [2]


def test_crawl_delay_still_wins_over_a_store_pause():
    c, _, t = client([])
    fast = c.fork(min_delay_seconds=2)
    fast._crawl_delay["shop.example.com"] = 10.0
    fast.mark_request("shop.example.com")
    fast.wait_turn("shop.example.com")
    assert t.sleeps == [10]
