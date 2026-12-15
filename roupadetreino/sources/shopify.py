"""Scraper for Shopify stores, through the public /products.json endpoint.

One request returns up to 250 products, so a whole catalogue usually takes
a handful of requests instead of thousands of page loads.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from ..classify import infer_gender
from ..collect import ProductEmit
from ..http import FetchError, PoliteClient
from ..models import FetchResult, ScrapedImage, ScrapedProduct, ScrapedVariant
from ..money import to_cents

log = logging.getLogger(__name__)

SIZE_OPTION_NAMES = {"size", "tamanho", "talla", "taille", "größe", "storlek", "maat"}
COLOUR_OPTION_NAMES = {"color", "colour", "cor", "colore", "couleur", "farbe", "färg", "kleur"}
_CURRENCY = re.compile(r"^[A-Z]{3}$")


class ShopifyScraper:
    """Reads a Shopify store's catalogue in pages of 250 products.

    market_path selects one of the store's country stores, e.g. "/en-pt" for
    Portugal: its /products.json then lists that country's prices (Alo:
    Portuguese prices in EUR instead of US prices in USD). The list does not
    say the currency, so after each collection one product page is opened to
    confirm it (see _confirm_currency). Wrong-currency prices are never saved.
    """

    def __init__(
        self,
        source: str,
        base_url: str,
        currency: str,
        market_path: str | None = None,
        page_size: int = 250,
        max_pages: int = 100,
    ) -> None:
        self.source = source
        self.currency = currency
        self.market_path = market_path
        self.store_url = base_url.rstrip("/") + (market_path or "")
        self.page_size = page_size
        self.max_pages = max_pages

    def fetch(self, client: PoliteClient, emit: ProductEmit | None = None) -> FetchResult:
        # The whole catalogue comes in a handful of requests and the currency is
        # confirmed only once it is all collected, so this store is saved in one
        # go (the orchestrator writes the returned products); `emit` is unused.
        result = FetchResult()
        seen: set[str] = set()
        for page in range(1, self.max_pages + 1):
            data = client.get_json(
                f"{self.store_url}/products.json",
                params={"limit": self.page_size, "page": page},
            )
            items = data.get("products") if isinstance(data, dict) else None
            if not isinstance(items, list):
                raise FetchError(f"{self.source}: response has no 'products' list (not a Shopify store?)")
            if not items:
                self._confirm_currency(client, result)
                return result
            for raw in items:
                try:
                    product = parse_product(raw, self.source, self.store_url, self.currency)
                except (KeyError, TypeError, ValueError) as exc:
                    note = f"product {raw.get('id', '?') if isinstance(raw, dict) else '?'}: {exc}"
                    log.warning("%s: skipped %s", self.source, note)
                    result.skipped.append(note)
                    continue
                if product.external_id in seen:
                    continue
                seen.add(product.external_id)
                result.products.append(product)
        # Never return a partial catalogue: it would mark unseen products inactive.
        raise FetchError(f"{self.source}: more than {self.max_pages} pages; raise max_pages")

    def _confirm_currency(self, client: PoliteClient, result: FetchResult) -> None:
        """Make sure the prices are in the configured currency, or save nothing.

        1. any currency stated in the list itself must match config;
        2. one extra request: the store's own page for the last product collected
           (the most recent, so its price is least likely to have changed since)
           states the currency ("price_currency") and its price must equal the list price.
           A store with a market_path must state it; a single-market store that
           doesn't is trusted with the configured currency.
        """
        wrong = sorted({v.currency for p in result.products for v in p.variants} - {self.currency})
        if wrong:
            raise FetchError(f"{self.source}: store lists prices in {', '.join(wrong)}, "
                             f"config says {self.currency}; nothing saved")
        if not result.products:
            return
        product = result.products[-1]
        listed = product.variants[0]
        data = client.get_json(f"{product.url}.json")
        try:
            page_variant = next(v for v in data["product"]["variants"] if str(v["id"]) == listed.external_id)
            page_price = to_cents(page_variant["price"])
        except (KeyError, TypeError, ValueError, StopIteration) as exc:
            raise FetchError(f"{self.source}: could not read {product.url}.json to confirm the currency") from exc
        stated = page_variant.get("price_currency")
        if stated is None and self.market_path:
            raise FetchError(f"{self.source}: product page does not state the currency; nothing saved")
        if stated is not None and stated != self.currency:
            raise FetchError(f"{self.source}: product page says {stated}, config says {self.currency}; nothing saved")
        if page_price != listed.price_cents:
            raise FetchError(f"{self.source}: product page price ({page_price}) differs from the list "
                             f"({listed.price_cents}) for {product.url}; nothing saved")


def parse_product(raw: dict[str, Any], source: str, base_url: str, currency: str) -> ScrapedProduct:
    option_kind = _option_kinds(raw.get("options") or [])

    variants: list[ScrapedVariant] = []
    colour_by_variant: dict[str, str | None] = {}
    for v in raw.get("variants") or []:
        size = colour = None
        for position in (1, 2, 3):
            value = v.get(f"option{position}")
            kind = option_kind.get(position)
            if value and kind == "size":
                size = str(value)
            elif value and kind == "colour":
                colour = str(value)
        price = to_cents(v["price"])
        compare_raw = v.get("compare_at_price")
        compare_at = to_cents(compare_raw) if compare_raw not in (None, "") else None
        if compare_at is not None and compare_at <= price:
            compare_at = None   # 0, or equal to the price: not a discount
        # Stores with several markets say which currency the price is in; trust that over config.
        returned = v.get("price_currency")
        variant_currency = returned if isinstance(returned, str) and _CURRENCY.match(returned) else currency
        variant = ScrapedVariant(
            external_id=str(v["id"]),
            price_cents=price,
            currency=variant_currency,
            in_stock=bool(v.get("available", False)),
            size=size,
            colour=colour,
            compare_at_cents=compare_at,
        )
        variants.append(variant)
        colour_by_variant[variant.external_id] = colour

    if not variants:
        raise ValueError("product has no variants")

    images: list[ScrapedImage] = []
    for img in raw.get("images") or []:
        url = img.get("src")
        if not isinstance(url, str) or not url.startswith("https://"):
            continue  # only plain https image URLs are stored
        colours = {colour_by_variant.get(str(vid)) for vid in img.get("variant_ids") or []}
        colours.discard(None)
        position = img.get("position")
        images.append(ScrapedImage(
            url=url,
            position=position if isinstance(position, int) and not isinstance(position, bool) else None,
            colour=colours.pop() if len(colours) == 1 else None,
        ))

    title = str(raw["title"]).strip()
    if not title:
        raise ValueError("product has no title")
    category = raw.get("product_type") or None
    return ScrapedProduct(
        source=source,
        external_id=str(raw["id"]),
        name=title,
        url=f"{base_url}/products/{raw['handle']}",
        category=category,
        variants=tuple(variants),
        images=tuple(images),
        gender=infer_gender(category, _tags(raw.get("tags")), title),
    )


def _tags(value: Any) -> list[str]:
    """Shopify returns tags as a list, or as one comma-separated string."""
    if isinstance(value, list):
        return [str(t) for t in value]
    if isinstance(value, str):
        return [t.strip() for t in value.split(",") if t.strip()]
    return []


def _option_kinds(options: list[dict[str, Any]]) -> dict[int, str]:
    kinds: dict[int, str] = {}
    for index, option in enumerate(options, start=1):
        name = str(option.get("name", "")).strip().lower()
        position = option.get("position", index)
        if name in SIZE_OPTION_NAMES:
            kinds[position] = "size"
        elif name in COLOUR_OPTION_NAMES:
            kinds[position] = "colour"
    return kinds
