"""Which products to keep, and who they are for (women / men / unisex)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from .models import ScrapedProduct

# Word boundaries keep "women" from also matching "men".
_WOMEN = re.compile(r"\b(bra|bras|sports bra|women|woman|womens|women's|female|ladies|mulher|mulheres|senhora|feminina|feminino|femininas|femininos)\b", re.I)
_MEN = re.compile(r"\b(men|man|mens|men's|male|homem|homens|senhor|masculina|masculino|masculinas|masculinos)\b", re.I)
_UNISEX = re.compile(r"\b(unisex|unissexo)\b", re.I)


def infer_gender(category: str | None, tags: Iterable[str] = (), name: str | None = None,
                 default: str = "unisex") -> str:
    """Women, men or unisex, from the first source that gives a clear signal.

    The store's category is trusted first, then its tags, then the product
    name. No signal at all (e.g. a cap or a water bottle) means `default`:
    unisex, unless the store only sells for one sex (see gender_by_category).
    """
    for text in (category or "", " ".join(tags), name or ""):
        gender = _signal(text)
        if gender:
            return gender
    return default


def default_gender(category: str | None, rules: Iterable[tuple[str, str]]) -> str:
    """The gender of the first rule whose category prefix matches (ignoring case), else unisex."""
    category = (category or "").lower()
    for prefix, gender in rules:
        if category.startswith(prefix.lower()):
            return gender
    return "unisex"


def _signal(text: str) -> str | None:
    women, men = bool(_WOMEN.search(text)), bool(_MEN.search(text))
    if _UNISEX.search(text) or (women and men):
        return "unisex"
    if women:
        return "women"
    if men:
        return "men"
    return None


@dataclass(frozen=True)
class ProductFilter:
    """Per-store rules for what goes into the database.

    Categories are matched by prefix, ignoring case, so "Accessories:Luxury"
    also excludes "Accessories:Luxury:Bag:Duffle". Exclusions win over
    inclusions. With no include list, everything not excluded is kept.
    """

    include_categories: tuple[str, ...] = ()
    exclude_categories: tuple[str, ...] = ()
    skip_zero_price: bool = True    # free/placeholder items (gift wrap, rewards, test products)

    def keep(self, product: ScrapedProduct) -> bool:
        category = (product.category or "").lower()
        if any(category.startswith(p.lower()) for p in self.exclude_categories):
            return False
        if self.include_categories and not any(
            category.startswith(p.lower()) for p in self.include_categories
        ):
            return False
        if self.skip_zero_price and all(v.price_cents == 0 for v in product.variants):
            return False
        return True

    def apply(self, products: list[ScrapedProduct]) -> tuple[list[ScrapedProduct], int]:
        kept = [p for p in products if self.keep(p)]
        return kept, len(products) - len(kept)
