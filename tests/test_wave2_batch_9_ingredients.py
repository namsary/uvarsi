"""Ingredients added for wave 2, batch 9 (modern family dishes).

Fresh ginger for the tikka masala, beef with broccoli, satay and the Asian
chicken noodle soup, and peanut butter for the satay sauce. Each one has an
exact USDA SR Legacy record, Slovak renderer forms, a practical purchase rule
and fail-closed flyer matching.
"""
from datetime import date
from decimal import Decimal

import pytest

from app.ingredient_catalog import load_ingredient_catalog
from app.offer_matcher import match_offers
from app.quantity_math import Quantity
from app.recipe_renderer import (
    _EXTRA_INGREDIENT_FORMS,
    _QUANTITY_NAMES,
    _REFERENCE_NAMES,
    _slovak_title_forms,
)
from app.regular_purchase import regular_purchase_rule


WAVE2_BATCH9_FDC_IDS = {
    "ginger": "169231",
    "peanut_butter": "172470",
}

WAVE2_BATCH9_RENDER_FORMS = {
    "ginger": ("zázvoru", "zázvor", "zázvoru", "zázvorom"),
    "peanut_butter": (
        "arašidového krému",
        "arašidový krém",
        "arašidového krému",
        "arašidovým krémom",
    ),
}


@pytest.fixture
def catalog():
    return load_ingredient_catalog()


def offer(**overrides):
    row = {
        "offer_key": "offer_123456789abc",
        "obchod": "Kaufland",
        "nazov": "Zázvor 1 kg",
        "jednotka": "kg",
        "cena": 3.99,
        "povodna": 4.99,
        "valid_from": "2026-11-26",
        "valid_to": "2026-12-02",
        "source_url": "https://example.test/kaufland-zazvor.jpg",
    }
    row.update(overrides)
    return row


def test_batch9_ingredients_use_exact_sr_legacy_records(catalog):
    for ingredient_id, fdc_id in WAVE2_BATCH9_FDC_IDS.items():
        ingredient = catalog.by_id(ingredient_id)
        source = ingredient.nutrition.source
        assert "USDA FoodData Central SR Legacy (April 2018)" in source
        assert f"FDC ID {fdc_id}," in source
        assert "https://fdc.nal.usda.gov/download-datasets/" in source
        assert ingredient.nutrition.verified_on == date(2026, 11, 26)


def test_batch9_nutrition_matches_the_cited_records(catalog):
    ginger = catalog.by_id("ginger").nutrition
    peanut = catalog.by_id("peanut_butter").nutrition

    assert (ginger.kcal, ginger.protein_g, ginger.fat_g, ginger.carbs_g) == (
        Decimal("80"), Decimal("1.82"), Decimal("0.75"), Decimal("17.77")
    )
    assert (peanut.kcal, peanut.protein_g, peanut.fat_g, peanut.carbs_g) == (
        Decimal("598"), Decimal("22.21"), Decimal("51.36"), Decimal("22.31")
    )


def test_batch9_ingredients_render_slovak_forms():
    title_forms = _slovak_title_forms()

    for ingredient_id, expected in WAVE2_BATCH9_RENDER_FORMS.items():
        quantity, reference, genitive, instrumental = expected
        assert _QUANTITY_NAMES[ingredient_id] == quantity
        assert _REFERENCE_NAMES[ingredient_id] == reference
        assert title_forms[ingredient_id] == {
            "genitive": genitive,
            "instrumental": instrumental,
        }
        assert reference in _EXTRA_INGREDIENT_FORMS[ingredient_id]


def test_batch9_yields_tags_and_allergens(catalog):
    ginger = catalog.by_id("ginger")
    peanut = catalog.by_id("peanut_butter")

    assert ginger.edible_ratio == Decimal("0.9")
    assert peanut.edible_ratio == Decimal("1")
    assert {tag.value for tag in ginger.diet_tags} == {"vegetarian", "vegan"}
    assert {tag.value for tag in peanut.diet_tags} == {"vegetarian", "vegan"}
    assert "peanuts" in peanut.allergens
    assert "seasoning" in ginger.roles


def test_peanut_butter_is_not_dairy_butter(catalog):
    assert catalog.resolve("arašidové maslo").id == "peanut_butter"
    assert catalog.resolve("arašidový krém").id == "peanut_butter"
    assert catalog.resolve("maslo").id == "butter"


def test_batch9_purchase_rules(catalog):
    ginger = regular_purchase_rule(catalog.by_id("ginger"), "g")
    peanut = regular_purchase_rule(catalog.by_id("peanut_butter"), "g")

    assert ginger.pricing_basis == "weight"
    assert peanut.package == Quantity(Decimal("350"), "g")
    assert peanut.pricing_basis == "package"


@pytest.mark.parametrize(
    ("product_name", "unit", "expected_id"),
    (
        ("Zázvor 1 kg", "kg", "ginger"),
        ("Zázvor čerstvý 1 kg", "kg", "ginger"),
        ("Arašidové maslo 350 g", "350 g", "peanut_butter"),
        ("Arašidový krém jemný 350 g", "350 g", "peanut_butter"),
        ("Arašidové maslo chrumkavé 340 g", "340 g", "peanut_butter"),
        ("Maslo 250 g", "250 g", "butter"),
    ),
)
def test_batch9_labels_match(catalog, product_name, unit, expected_id):
    matched = match_offers([offer(nazov=product_name, jednotka=unit)], catalog)

    assert [item.ingredient.id for item in matched] == [expected_id]


@pytest.mark.parametrize(
    ("product_name", "unit"),
    (
        ("Zázvor mletý 20 g", "20 g"),
        ("Zázvor nakladaný 190 g", "190 g"),
        ("Sushi zázvor 190 g", "190 g"),
        ("Kandizovaný zázvor 100 g", "100 g"),
        ("Zázvorový sirup 500 ml", "500 ml"),
        ("Arašidový krém s čokoládou 350 g", "350 g"),
        ("Arašidové maslo proteínové 500 g", "500 g"),
        ("Arašidy solené 200 g", "200 g"),
    ),
)
def test_batch9_lookalikes_fail_closed(catalog, product_name, unit):
    assert match_offers([offer(nazov=product_name, jednotka=unit)], catalog) == ()
