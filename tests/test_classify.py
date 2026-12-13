import pytest

from roupadetreino.classify import ProductFilter, default_gender, infer_gender
from roupadetreino.models import ScrapedVariant
from tests.conftest import make_product


@pytest.mark.parametrize("category, tags, name, expected", [
    ("Women:Bottoms:Leggings", [], None, "women"),
    ("Men:Tops:Short Sleeves", [], None, "men"),
    ("Accessories:Socks", ["BVCategory:Women"], None, "women"),      # tags when category is silent
    ("Accessories:Hats:Caps", [], "Classic Cap", "unisex"),         # no signal at all
    (None, [], "Women's Training Shorts", "women"),                  # name as last resort
    (None, [], "Men's Hoodie", "men"),
    ("Unisex Tees", [], None, "unisex"),
    (None, ["women", "men"], None, "unisex"),                       # both signals
    ("Women:Tops", ["BVCategory:Men"], None, "women"),               # category beats tags
    (None, [], "Calções Homem", "men"),
    (None, [], "Leggings Mulher", "women"),
    (None, ["master-woman-sale"], None, "women"),
    (None, [], "MP Feminina Basics Barrel Leg Calças de treino", "women"),
    (None, [], "Calções Running Masculino", "men"),
])
def test_infer_gender(category, tags, name, expected):
    assert infer_gender(category, tags, name) == expected


def test_women_never_counts_as_men():
    assert infer_gender("Womens Shorts") == "women"
    assert infer_gender(None, ["YCRF_reviews:women"]) == "women"


def product(category, price=3800):
    p = make_product(variants=(ScrapedVariant("v", price, "EUR", True),))
    return p.__class__(**{**p.__dict__, "category": category})


def test_exclusions_match_by_prefix_ignoring_case():
    f = ProductFilter(exclude_categories=("Accessories:Luxury", "internal"))
    assert not f.keep(product("Accessories:Luxury:Bag:Duffle"))
    assert not f.keep(product("Internal"))
    assert f.keep(product("Accessories:Socks"))
    assert f.keep(product("Women:Bottoms:Leggings"))
    assert f.keep(product(None))                  # no include list: unknown category kept


def test_include_list_and_exclusions_win():
    f = ProductFilter(include_categories=("Women:", "Men:"), exclude_categories=("Women:Accessories:Hair",))
    assert f.keep(product("Women:Bras"))
    assert f.keep(product("Men:Tops"))
    assert not f.keep(product("Accessories:Socks"))
    assert not f.keep(product("Women:Accessories:Hair Management:Hair Ties"))
    assert not f.keep(product(None))


def test_zero_price_products_are_skipped_by_default():
    assert not ProductFilter().keep(product("Women:Tops", price=0))
    assert ProductFilter(skip_zero_price=False).keep(product("Women:Tops", price=0))


def test_apply_counts_what_was_filtered():
    f = ProductFilter(exclude_categories=("DNU",))
    kept, filtered = f.apply([product("DNU"), product("Women:Tops"), product("Beauty", price=0)])
    assert len(kept) == 1 and filtered == 2


def test_default_gender_by_category_prefix():
    rules = (("Apparel", "men"),)
    assert default_gender("apparel:T-shirts", rules) == "men"
    assert default_gender("Accessories:Belts", rules) == "unisex"
    assert default_gender(None, rules) == "unisex"
    # a clear signal in the name still wins over the store default
    assert infer_gender("Apparel", (), "Women's tank", default="men") == "women"


def test_a_bra_is_womens_even_in_a_mens_category():
    assert infer_gender("Apparel:Tank Tops", (), "Gasp Strappy Bra", default="men") == "women"
    assert infer_gender(None, (), "Brave tee") == "unisex"
