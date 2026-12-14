"""Scraper for GASP (https://www.gaspofficial.com): Centra + Next.js.

The sizes and their stock are not in the HTML the server sends: once the page
is in the browser, its JavaScript asks Centra's checkout API for them
(.../checkout-api.../products/<id>). So each product page is loaded in a
headless browser (browser.py) and the answer to that call is read.

1. sitemap.xml (listed in robots.txt) gives every product page (/p/...);
   each colour is a page of its own.
2. Each page is rendered; the product ID in the page's own data
   (__NEXT_DATA__) says which API answer belongs to it.
3. That answer gives name, colour, category, price (for the market the
   store picks for us: Portugal, in EUR), the "was" price, and every size
   with its stock.

One page per product, about 860 pages: a bit under 2 hours at the polite
pace set in config.yaml.
"""

from __future__ import annotations

import html
import json
import logging
import re
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from decimal import Decimal
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

from ..browser import PageGoneError, PoliteBrowser, ProductNotFoundError, RenderedPage
from ..classify import infer_gender
from ..http import BlockedError, FetchError, PoliteClient
from ..models import FetchResult, ScrapedImage, ScrapedProduct, ScrapedVariant
from ..money import to_cents
from .myprotein import read_sitemap

log = logging.getLogger(__name__)

SITEMAP_PATH = "/sitemap.xml"
API_PRODUCT = re.compile(r"/checkout-api[^/]*/products/(\d+)$")
_NEXT_DATA = re.compile(r"<script[^>]*id=[\"']__NEXT_DATA__[\"'][^>]*>(.*?)</script>", re.S | re.I)
_PRICE_CURRENCY = re.compile(r"([A-Z]{3})\s*$")


class NotForSaleError(FetchError):
    """The store returned the product but with no price: not for sale here.

    Centra serves the page in every market; for a product it does not sell in
    this one, the API answers with an empty price. That is not a scraping
    failure, so it does not count towards the failure budget (but too many of
    them means the store has changed, which the fetch loop guards against).
    """


class Renderer(Protocol):
    def render(self, url: str, capture: re.Pattern[str]) -> RenderedPage: ...


BrowserFactory = Callable[[PoliteClient, frozenset[str]], AbstractContextManager[Renderer]]


class GaspScraper:
    def __init__(
        self,
        source: str,
        base_url: str,
        currency: str,
        api_host: str,
        include_paths: Iterable[str] = ("/p/",),
        gender_by_category: Iterable[tuple[str, str]] = (),
        max_products: int = 3000,
        max_failure_ratio: float = 0.05,
        max_unsold_ratio: float = 0.20,
        browser_factory: BrowserFactory = PoliteBrowser,
    ) -> None:
        self.source = source
        self.base_url = base_url.rstrip("/")
        self.host = urlsplit(self.base_url).netloc
        self.currency = currency
        self.api_host = api_host
        self.include_paths = tuple(include_paths) or ("/p/",)
        self.gender_rules = tuple(gender_by_category)
        self.max_products = max_products
        self.max_failure_ratio = max_failure_ratio
        self.max_unsold_ratio = max_unsold_ratio
        self.browser_factory = browser_factory

    def fetch(self, client: PoliteClient) -> FetchResult:
        urls = self.product_urls(client)
        if not urls:
            raise FetchError(f"{self.source}: the sitemap lists no product page")
        if len(urls) > self.max_products:
            raise FetchError(f"{self.source}: sitemap lists {len(urls)} products, above max_products "
                             f"({self.max_products})")
        log.info("%s: %d product pages to render", self.source, len(urls))

        result = FetchResult()
        seen: set[str] = set()
        attempted = failures = not_for_sale = 0

        def fail(note: str) -> None:
            nonlocal failures
            failures += 1
            result.skipped.append(note)
            log.warning("%s: skipped %s", self.source, note)

        def unsold(note: str) -> None:
            nonlocal not_for_sale
            not_for_sale += 1
            result.skipped.append(note)
            log.info("%s: not for sale here, %s", self.source, note)

        with self.browser_factory(client, frozenset({self.host, self.api_host})) as browser:
            for number, url in enumerate(urls, start=1):
                if not client.allowed(url):
                    result.skipped.append(f"{url}: robots.txt disallows it")
                    continue
                attempted += 1
                try:
                    page = browser.render(url, API_PRODUCT)
                    product = parse_page(page, self.source, self.gender_rules)
                except BlockedError:
                    raise                 # the site refused us: stop this store, save nothing
                except PageGoneError as exc:
                    result.skipped.append(f"{url}: gone ({exc})")   # stale sitemap entry, not a failure
                    attempted -= 1
                except (ProductNotFoundError, NotForSaleError) as exc:
                    unsold(f"{url}: {exc}")   # not sold in this market, not a scraping failure
                except (FetchError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
                    fail(f"{url}: {exc}")
                else:
                    if product.external_id not in seen:
                        seen.add(product.external_id)
                        result.products.append(product)
                if number % 100 == 0:
                    log.info("%s: %d/%d pages rendered", self.source, number, len(urls))
                if failures >= 25 and failures * 2 > attempted:
                    raise FetchError(f"{self.source}: {failures} of the first {attempted} pages failed; "
                                     "the site has probably changed")

        allowed = max(10, int(attempted * self.max_failure_ratio))
        if failures > allowed:
            raise FetchError(f"{self.source}: {failures} of {attempted} product pages failed "
                             f"(more than {allowed}); nothing saved")
        unsold_allowed = int(attempted * self.max_unsold_ratio)
        if not_for_sale > unsold_allowed:
            raise FetchError(f"{self.source}: {not_for_sale} of {attempted} product pages were not for sale "
                             f"here (more than {unsold_allowed}); the store has probably changed; nothing saved")
        wrong = sorted({v.currency for p in result.products for v in p.variants} - {self.currency})
        if wrong:
            raise FetchError(f"{self.source}: the store priced in {', '.join(wrong)}, "
                             f"config says {self.currency}; nothing saved")
        log.info("%s: %d products, %d not for sale here, %d failures",
                 self.source, len(result.products), not_for_sale, failures)
        return result

    def product_urls(self, client: PoliteClient) -> list[str]:
        """Product page URLs from the sitemap, in scope, without duplicates."""
        urls: dict[str, None] = {}
        for url in read_sitemap(client, self.base_url + SITEMAP_PATH):
            parts = urlsplit(url)
            if (parts.scheme == "https" and parts.netloc == self.host
                    and any(parts.path.startswith(p) for p in self.include_paths)):
                urls[urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))] = None
        return list(urls)


# -- one page ---------------------------------------------------------------

def parse_page(page: RenderedPage, source: str,
               gender_rules: Iterable[tuple[str, str]] = ()) -> ScrapedProduct:
    """The product on one rendered page, from the API answer that belongs to it."""
    page_id = page_product_id(page.html)
    if not page_id:
        raise ValueError("no product data on the page")
    for data in page.captured:
        product = data.get("product") if isinstance(data, dict) else None
        if isinstance(product, dict) and _text(product.get("product")) == page_id:
            return parse_product(product, page.url, source, gender_rules)
    raise ValueError(f"the store's API sent no data for product {page_id}")


def page_product_id(page: str) -> str | None:
    """The product ID in the page's own Next.js data."""
    match = _NEXT_DATA.search(page)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
        return _text(data["props"]["pageProps"]["product"]["product"]) or None
    except (ValueError, KeyError, TypeError):
        return None


def parse_product(raw: dict[str, Any], page_url: str, source: str,
                  gender_rules: Iterable[tuple[str, str]] = ()) -> ScrapedProduct:
    external_id = _text(raw.get("product"))
    if not external_id:
        raise ValueError("product has no ID")
    name = _text(raw.get("name"))
    if not name:
        raise ValueError(f"product {external_id} has no name")
    colour = _text(raw.get("variantName")) or None
    names = raw.get("categoryName")
    category = ":".join(t for t in (_text(n) for n in names) if t) if isinstance(names, list) else ""
    category = category or None

    if raw.get("price") is None and raw.get("priceAsNumber") is None:
        raise NotForSaleError(f"product {external_id} has no price: not for sale in this market")
    currency = _currency(raw.get("price"), external_id)
    price = to_cents(_amount(raw.get("priceAsNumber"), external_id))
    compare_at = None
    before = raw.get("priceBeforeDiscountAsNumber")
    if before is not None:
        if _currency(raw.get("priceBeforeDiscount"), external_id) != currency:
            raise ValueError(f"product {external_id}: 'was' price in another currency")
        compare_at = to_cents(_amount(before, external_id))
        if compare_at <= price:
            compare_at = None     # not a discount

    variants = []
    for item in raw.get("items") or []:
        if not isinstance(item, dict):
            continue
        item_id = _text(item.get("item"))
        if not item_id:
            raise ValueError(f"product {external_id}: a size has no ID")
        variants.append(ScrapedVariant(
            external_id=item_id,
            price_cents=price,
            currency=currency,
            in_stock=_in_stock(item.get("stock"), item_id),
            size=_text(item.get("name")) or None,
            colour=colour,
            compare_at_cents=compare_at,
        ))
    if not variants:
        raise ValueError(f"product {external_id} has no sizes")

    images = []
    media = raw.get("media")
    files = media.get("standard") if isinstance(media, dict) else None
    for url in files if isinstance(files, list) else []:
        if isinstance(url, str) and url.startswith("https://") and url not in (i.url for i in images):
            images.append(ScrapedImage(url=url, position=len(images) + 1, colour=colour))

    parts = urlsplit(page_url)
    return ScrapedProduct(
        source=source,
        external_id=external_id,
        name=name,
        url=urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")),
        category=category,
        variants=tuple(variants),
        images=tuple(images),
        gender=infer_gender(category, (), name, default=_store_gender(category, raw, tuple(gender_rules))),
    )


def _store_gender(category: str | None, raw: dict[str, Any], rules: tuple[tuple[str, str], ...]) -> str:
    """The gender_by_category default: the first rule that matches the main
    category, else the first that matches any of the product's other categories.

    A sale tee's main category is "Sale:Tees" (no rule), but it is also in
    "Apparel:..."; a belt's main category "Accessories:..." matches its own
    rule first, so it stays unisex even if it is also listed under Apparel.
    """
    others = [c.get("name") for c in raw.get("categories") or [] if isinstance(c, dict)]
    names = [category] + [":".join(_text(n) for n in o) for o in others if isinstance(o, list)]
    for name in names:
        for prefix, gender in rules:
            if name and name.lower().startswith(prefix.lower()):
                return gender
    return "unisex"


def _currency(price_text: Any, external_id: str) -> str:
    """Centra writes prices as "44.90 EUR": the currency is the code at the end."""
    match = _PRICE_CURRENCY.search(price_text) if isinstance(price_text, str) else None
    if not match:
        raise ValueError(f"product {external_id}: price {price_text!r} states no currency")
    return match.group(1)


def _amount(value: Any, external_id: str) -> int | Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError(f"product {external_id}: price {value!r} is not a number")
    return value


def _in_stock(value: Any, item_id: str) -> bool:
    if isinstance(value, str) and value.strip().lower() in ("yes", "no"):
        return value.strip().lower() == "yes"
    if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
        return value > 0
    if isinstance(value, str) and value.strip().isdigit():
        return int(value) > 0
    raise ValueError(f"size {item_id}: unknown stock value {value!r}")


def _text(value: Any) -> str:
    if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return ""
    return " ".join(html.unescape(value).split())
