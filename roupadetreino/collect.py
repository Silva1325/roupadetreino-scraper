"""Receives the products a scraper produces, as it produces them.

A scraper hands each product to a Collector. With a sink (the orchestrator's,
which writes to the database) the Collector forwards each product at once, so a
store's work is saved as it goes and a block part-way through keeps what was
already collected. Without a sink it keeps the products and returns them whole,
which is what the scrapers' own tests rely on.

Either way the Collector refuses, the moment it appears, any product priced in
a currency other than the one config expects: a store that has silently
switched market must never have its prices saved as if they were in the right
currency. (This replaces the once-at-the-end sweep each scraper used to do,
which a streamed scraper can no longer run: its products are already gone.)
"""

from __future__ import annotations

from collections.abc import Callable

from .http import FetchError
from .models import FetchResult, ScrapedProduct

ProductEmit = Callable[[ScrapedProduct], None]


class Collector:
    def __init__(self, source: str, currency: str, emit: ProductEmit | None = None) -> None:
        self.source = source
        self.currency = currency
        self._emit = emit
        self.products: list[ScrapedProduct] = []   # kept only when there is no sink
        self.skipped: list[str] = []
        self.count = 0                              # products accepted, sink or not

    def add(self, product: ScrapedProduct) -> None:
        wrong = sorted({v.currency for v in product.variants} - {self.currency})
        if wrong:
            raise FetchError(f"{self.source}: priced in {', '.join(wrong)}, "
                             f"config says {self.currency}; stopping this store")
        self.count += 1
        if self._emit is None:
            self.products.append(product)
        else:
            self._emit(product)

    def skip(self, note: str) -> None:
        self.skipped.append(note)

    def result(self) -> FetchResult:
        """What the scraper returns: the kept products (empty when streaming)
        and a note for every page it skipped."""
        return FetchResult(products=self.products, skipped=self.skipped)
