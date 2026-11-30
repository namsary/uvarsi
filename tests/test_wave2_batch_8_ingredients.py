"""Ingredients added for wave 2, batch 8 (vegetarian and plant-based dishes).

A fresh eggplant for ratatouille and hulled buckwheat groats for the Slovak
pohánka with mushrooms. Each one has an exact USDA SR Legacy record, Slovak
renderer forms, a practical purchase rule and fail-closed flyer matching.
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


WAVE2_BATCH8_FDC_IDS = {
    "eggplant": "169228",
    "buckwheat": "170286",
}

WAVE2_BATCH8_RENDER_FORMS = {
    "eggplant": ("baklažánu", "baklažán", "baklažánu", "baklažánom"),
    "buckwheat": ("lúpanej pohánky", "lúpanú pohánku", "pohánky", "pohánkou"),
}


@pytest.fixture
def catalog():
    return load_ingredient_catalog()


def offer(**overrides):
    row = {
        "offer_key": "offer_123456789abc",
        "obchod": "Kaufland",
        "nazov": "Baklažán 1 kg",
        "jednotka": "1 kg",
        "cena": 1.99,
        "povodna": 2.49,
        "valid_from": "2026-11-26",
        "valid_to": "2026-12-02",
        "source_url": "https://example.test/kaufland-baklazan.jpg",
    }
    row.update(overrides)
    return row


def test_batch8_ingredients_use_exact_sr_legacy_records(catalog):
    for ingredient_id, fdc_id in WAVE2_BATCH8_FDC_IDS.items():
        ingredient = catalog.by_id(ingredient_id)
        source = ingredient.nutrition.source
        assert "USDA FoodData Central SR Legacy (April 2018)" in source
        assert f"FDC ID {fdc_id}," in source
        assert "https://fdc.nal.usda.gov/download-datasets/" in source
        assert ingredient.nutrition.verified_on == date(2026, 11, 26)


def test_batch8_nutrition_matches_the_cited_records(catalog):
    eggplant = catalog.by_id("eggplant").nutrition
    buckwheat = catalog.by_id("buckwheat").nutrition

    assert (eggplant.kcal, eggplant.protein_g, eggplant.fat_g, eggplant.carbs_g) == (
        Decimal("25"), Decimal("0.98"), Decimal("0.18"), Decimal("5.88")
    )
    assert (
        buckwheat.kcal, buckwheat.protein_g, buckwheat.fat_g, buckwheat.carbs_g
    ) == (Decimal("343"), Decimal("13.25"), Decimal("3.4"), Decimal("71.5"))


def test_batch8_ingredients_are_plant_based_and_render_slovak_forms(catalog):
    title_forms = _slovak_title_forms()

    for ingredient_id, expected in WAVE2_BATCH8_RENDER_FORMS.items():
        quantity, reference, genitive, instrumental = expected
        assert _QUANTITY_NAMES[ingredient_id] == quantity
        assert _REFERENCE_NAMES[ingredient_id] == reference
        assert title_forms[ingredient_id] == {
            "genitive": genitive,
            "instrumental": instrumental,
        }
        assert {tag.value for tag in catalog.by_id(ingredient_id).diet_tags} == {
            "vegetarian",
            "vegan",
        }
    assert "baklažán" in _EXTRA_INGREDIENT_FORMS["eggplant"]
    assert "pohánku" in _EXTRA_INGREDIENT_FORMS["buckwheat"]
    assert catalog.by_id("eggplant").edible_ratio == Decimal("0.9")
    assert catalog.by_id("buckwheat").edible_ratio == Decimal("1")
    assert not catalog.by_id("buckwheat").allergens


def test_buckwheat_is_not_barley_and_resolves_from_common_names(catalog):
    assert catalog.resolve("pohánka").id == "buckwheat"
    assert catalog.resolve("pohánka lúpaná").id == "buckwheat"
    assert catalog.resolve("lúpaná pohánka").id == "buckwheat"
    assert catalog.resolve("krúpy").id == "barley"
    assert catalog.resolve("baklažán").id == "eggplant"


def test_batch8_purchase_rules(catalog):
    buckwheat = regular_purchase_rule(catalog.by_id("buckwheat"), "g")
    eggplant = regular_purchase_rule(catalog.by_id("eggplant"), "g")

    assert buckwheat.package == Quantity(Decimal("500"), "g")
    assert buckwheat.pricing_basis == "package"
    assert eggplant.pricing_basis == "weight"


@pytest.mark.parametrize(
    ("product_name", "unit", "expected_id"),
    (
        ("Baklažán 1 kg", "1 kg", "eggplant"),
        ("Baklažán fialový 1 kg", "1 kg", "eggplant"),
        ("Pohánka lúpaná 500 g", "500 g", "buckwheat"),
        ("Lúpaná pohánka 500 g", "500 g", "buckwheat"),
        ("Pohánka celá 400 g", "400 g", "buckwheat"),
    ),
)
def test_batch8_labels_match(catalog, product_name, unit, expected_id):
    matched = match_offers([offer(nazov=product_name, jednotka=unit)], catalog)

    assert [item.ingredient.id for item in matched] == [expected_id]


@pytest.mark.parametrize(
    ("product_name", "unit"),
    (
        ("Baklažán grilovaný v oleji 280 g", "280 g"),
        ("Baklažán nakladaný 300 g", "300 g"),
        ("Baklažán pečený nátierka 200 g", "200 g"),
        ("Pohánka vločky 250 g", "250 g"),
        ("Pohánka múka 500 g", "500 g"),
        ("Pohánka instantná kaša 65 g", "65 g"),
        ("Pohánka s kakaom 200 g", "200 g"),
    ),
)
def test_batch8_lookalikes_fail_closed(catalog, product_name, unit):
    assert match_offers([offer(nazov=product_name, jednotka=unit)], catalog) == ()
