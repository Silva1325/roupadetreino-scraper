"""Scraper for Gymshark's European store (https://eu.gymshark.com).

Gymshark runs Shopify behind a Next.js storefront. The handy /products.json
endpoint answers 403, but every product page is public (HTTP 200) and carries
its data embedded in the page's own Next.js blob (__NEXT_DATA__), under
props.pageProps.productData. One page per product, so a full catalogue takes
a few hours at the polite pace set in config.yaml.

Why that blob and not the page's schema.org JSON-LD: the JSON-LD states no
gender and carries no "was" price, so a sale would be saved as if it were the
normal price. The Next.js blob has both, plus a stable id and the in-stock
flag for every size.

- productData.product: name, colour, category (division:category:subcategory),
  gender, images, and availableSizes (each size with its price, id and stock).
- productData.variants[].currencyCode: the currency, which the product node
  itself does not state (the EU store is a single EUR market, but it is
  confirmed here and wrong-currency prices are never saved).

Each colour is a page of its own (its own handle in the sitemap), so one page
maps to one product, as on MyProtein.
"""

from __future__ import annotations

import html
import json
import logging
import re
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ..classify import infer_gender
from ..http import BlockedError, FetchError, PoliteClient
from ..models import FetchResult, ScrapedImage, ScrapedProduct, ScrapedVariant
from ..money import to_cents
from .myprotein import read_sitemap

log = logging.getLogger(__name__)

SITEMAP_PATH = "/sitemap.xml"
PRODUCT_SITEMAP_PREFIX = "/sitemap_products"   # the default locale's product sitemap(s)
PRODUCT_PATH = "/products/"
# Shopify's placeholder sizes for a product that has only one: stored as no size.
PLACEHOLDER_SIZES = {"default title", "one size", "one-size", "os"}

_NEXT_DATA = re.compile(r"<script[^>]*id=[\"']__NEXT_DATA__[\"'][^>]*>(.*?)</script>", re.S | re.I)
_CURRENCY = re.compile(r"^[A-Z]{3}$")


class GymsharkScraper:
    def __init__(
        self,
        source: str,
        base_url: str,
        currency: str,
        max_products: int = 5000,
        max_failure_ratio: float = 0.05,
    ) -> None:
        self.source = source
        self.base_url = base_url.rstrip("/")
        self.host = urlsplit(self.base_url).netloc
        self.currency = currency
        self.max_products = max_products
        self.max_failure_ratio = max_failure_ratio

    # -- collection -------------------------------------------------------

    def fetch(self, client: PoliteClient) -> FetchResult:
        urls = self.product_urls(client)
        if not urls:
            raise FetchError(f"{self.source}: the sitemap lists no product page")
        if len(urls) > self.max_products:
            raise FetchError(f"{self.source}: sitemap lists {len(urls)} products, above max_products "
                             f"({self.max_products})")
        log.info("%s: %d product pages to read", self.source, len(urls))

        result = FetchResult()
        seen: set[str] = set()
        attempted = failures = 0

        def fail(note: str) -> None:
            nonlocal failures
            failures += 1
            result.skipped.append(note)
            log.warning("%s: skipped %s", self.source, note)

        for number, url in enumerate(urls, start=1):
            if not client.allowed(url):
                result.skipped.append(f"{url}: robots.txt disallows it")
                continue
            attempted += 1
            try:
                page, final_url = client.get_text(url)
                product = parse_page(page, final_url, self.source)
            except BlockedError:
                raise                 # the site refused us: stop this store, save nothing
            except (FetchError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
                fail(f"{url}: {exc}")
            else:
                if product.external_id not in seen:
                    seen.add(product.external_id)
                    result.products.append(product)
            if number % 100 == 0:
                log.info("%s: %d/%d pages read", self.source, number, len(urls))
            if failures >= 25 and failures * 2 > attempted:
                raise FetchError(f"{self.source}: {failures} of the first {attempted} pages failed; "
                                 "the site has probably changed")

        allowed = max(10, int(attempted * self.max_failure_ratio))
        if failures > allowed:
            raise FetchError(f"{self.source}: {failures} of {attempted} product pages failed "
                             f"(more than {allowed}); nothing saved")
        wrong = sorted({v.currency for p in result.products for v in p.variants} - {self.currency})
        if wrong:
            raise FetchError(f"{self.source}: pages state prices in {', '.join(wrong)}, "
                             f"config says {self.currency}; nothing saved")
        return result

    def product_urls(self, client: PoliteClient) -> list[str]:
        """Product page URLs from the sitemap, in scope, without duplicates.

        /sitemap.xml is an index. Only this store's own product sitemap(s) are
        followed (not the Spanish /es-ES/ ones, nor the pages/collections ones);
        a product URL listed straight in the index is kept too.
        """
        urls: dict[str, None] = {}
        child_sitemaps: list[str] = []
        for loc in read_sitemap(client, self.base_url + SITEMAP_PATH):
            parts = urlsplit(loc)
            if parts.netloc != self.host:
                continue
            if parts.scheme == "https" and parts.path.startswith(PRODUCT_PATH):
                urls[_clean(loc)] = None
            elif parts.path.startswith(PRODUCT_SITEMAP_PREFIX):
                child_sitemaps.append(loc)
        for sitemap in child_sitemaps:
            for loc in read_sitemap(client, sitemap):
                parts = urlsplit(loc)
                if parts.scheme == "https" and parts.netloc == self.host and parts.path.startswith(PRODUCT_PATH):
                    urls[_clean(loc)] = None
        return list(urls)


# -- one page ---------------------------------------------------------------

def parse_page(page: str, page_url: str, source: str) -> ScrapedProduct:
    """The product on one page, from its embedded Next.js data."""
    data = _product_data(page)
    product = data["product"]

    external_id = _text(product.get("id"))
    if not external_id:
        raise ValueError("product has no ID")
    name = _text(product.get("title"))
    if not name:
        raise ValueError(f"product {external_id} has no name")
    colour = _text(product.get("colour")) or None
    category = _category(product)
    currency = _currency(data, external_id)

    compare_at = _amount_or_none(product.get("compareAtPrice"), external_id)
    variants: list[ScrapedVariant] = []
    seen_sizes: set[str] = set()
    for size in product.get("availableSizes") or []:
        if not isinstance(size, dict):
            continue
        size_id = _text(size.get("id"))
        if not size_id:
            raise ValueError(f"product {external_id}: a size has no ID")
        if size_id in seen_sizes:
            continue
        seen_sizes.add(size_id)
        price = to_cents(_amount(size.get("price"), external_id))
        was = to_cents(compare_at) if compare_at is not None else None
        variants.append(ScrapedVariant(
            external_id=size_id,
            price_cents=price,
            currency=currency,
            in_stock=bool(size.get("inStock")),
            size=_size(size.get("size")),
            colour=colour,
            compare_at_cents=was if was is not None and was > price else None,
        ))
    if not variants:
        raise ValueError(f"product {external_id} has no sizes")

    parts = urlsplit(page_url)
    return ScrapedProduct(
        source=source,
        external_id=external_id,
        name=name,
        url=urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")),
        category=category,
        variants=tuple(variants),
        images=_images(product, colour),
        gender=_gender(product.get("gender"), category, name),
    )


def _product_data(page: str) -> dict[str, Any]:
    """The productData object from the page's __NEXT_DATA__ blob."""
    match = _NEXT_DATA.search(page)
    if not match:
        raise ValueError("no __NEXT_DATA__ on the page")
    try:
        # Decimal, never float: a price such as 19.99 must stay exact.
        data = json.loads(match.group(1), parse_float=Decimal)
        product_data = data["props"]["pageProps"]["productData"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError("no product data on the page") from exc
    if not isinstance(product_data, dict) or not isinstance(product_data.get("product"), dict):
        raise ValueError("no product data on the page")
    return product_data


def _currency(data: dict[str, Any], external_id: str) -> str:
    """The currency, from the matching entry in productData.variants (else any
    entry's). The product node itself does not state it."""
    variants = data.get("variants")
    entries = variants if isinstance(variants, list) else []
    for want_match in (True, False):          # the product's own colour first, then any
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if want_match and _text(entry.get("id")) != external_id:
                continue
            code = entry.get("currencyCode")
            if isinstance(code, str) and _CURRENCY.match(code):
                return code
    raise ValueError(f"product {external_id}: no currency in the page data")


def _category(product: dict[str, Any]) -> str | None:
    """division:category:subcategory, e.g. "apparel:sports bras:v-neck".

    A product the store leaves unclassified (division, category and
    subcategory all empty) keeps only its title as a label: the one such item
    is the gift card, which the store excludes through config.
    """
    parts = [t for t in (_text(product.get(k)) for k in ("division", "category", "subcategory")) if t]
    if parts:
        return ":".join(parts)
    return _text(product.get("title")) or None


def _gender(value: Any, category: str | None, name: str) -> str:
    """'men', 'women' or 'unisex' from the store's own gender codes (m / f).

    Both codes, or neither, means unisex; when the field is missing the name
    and category are tried, as for the other stores.
    """
    if isinstance(value, list):
        codes = {str(code).strip().lower() for code in value}
        men = bool(codes & {"m", "male", "men", "mens"})
        women = bool(codes & {"f", "w", "female", "women", "womens"})
        if men and not women:
            return "men"
        if women and not men:
            return "women"
        if men and women:
            return "unisex"
    return infer_gender(category, (), name)


def _images(product: dict[str, Any], colour: str | None) -> tuple[ScrapedImage, ...]:
    """Plain https image URLs, the featured one first, each kept once."""
    images: list[ScrapedImage] = []
    seen: set[str] = set()

    def add(media: Any) -> None:
        if not isinstance(media, dict):
            return
        url = media.get("src") or media.get("url")
        if isinstance(url, str) and url.startswith("https://") and url not in seen:
            seen.add(url)
            images.append(ScrapedImage(url=url, position=len(images) + 1, colour=colour))

    add(product.get("featuredMedia"))
    for media in product.get("media") or []:
        add(media)
    return tuple(images)


def _size(value: Any) -> str | None:
    text = _text(value)
    if not text or text.lower() in PLACEHOLDER_SIZES:
        return None
    return text


def _amount(value: Any, external_id: str) -> int | Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError(f"product {external_id}: price {value!r} is not a number")
    return value


def _amount_or_none(value: Any, external_id: str) -> int | Decimal | None:
    return None if value is None else _amount(value, external_id)


def _text(value: Any) -> str:
    if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return ""
    return " ".join(html.unescape(value).split())


def _clean(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
