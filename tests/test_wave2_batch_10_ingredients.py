"""Ingredients added for wave 2, batch 10 (high-protein dishes).

A raw pork tenderloin for the medallions on bean purée and liquid pasteurised
egg whites for the egg-white omelette. Each one has an exact USDA SR Legacy
record, Slovak renderer forms, a practical purchase rule and fail-closed
flyer matching.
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


WAVE2_BATCH10_FDC_IDS = {
    "pork_tenderloin": "168312",
    "egg_white": "172183",
}

WAVE2_BATCH10_RENDER_FORMS = {
    "pork_tenderloin": (
        "bravčovej panenky",
        "bravčovú panenku",
        "bravčovej panenky",
        "bravčovou panenkou",
    ),
    "egg_white": (
        "vaječných bielkov",
        "vaječné bielky",
        "vaječných bielkov",
        "vaječnými bielkami",
    ),
}


@pytest.fixture
def catalog():
    return load_ingredient_catalog()


def offer(**overrides):
    row = {
        "offer_key": "offer_123456789abc",
        "obchod": "Kaufland",
        "nazov": "Bravčová panenka 1 kg",
        "jednotka": "kg",
        "cena": 8.99,
        "povodna": 10.99,
        "valid_from": "2026-11-26",
        "valid_to": "2026-12-02",
        "source_url": "https://example.test/kaufland-panenka.jpg",
    }
    row.update(overrides)
    return row


def test_batch10_ingredients_use_exact_sr_legacy_records(catalog):
    for ingredient_id, fdc_id in WAVE2_BATCH10_FDC_IDS.items():
        ingredient = catalog.by_id(ingredient_id)
        source = ingredient.nutrition.source
        assert "USDA FoodData Central SR Legacy (April 2018)" in source
        assert f"FDC ID {fdc_id}," in source
        assert "https://fdc.nal.usda.gov/download-datasets/" in source
        assert ingredient.nutrition.verified_on == date(2026, 11, 26)


def test_batch10_nutrition_matches_the_cited_records(catalog):
    pork = catalog.by_id("pork_tenderloin").nutrition
    whites = catalog.by_id("egg_white").nutrition

    assert (pork.kcal, pork.protein_g, pork.fat_g, pork.carbs_g) == (
        Decimal("120"), Decimal("20.65"), Decimal("3.53"), Decimal("0")
    )
    assert (whites.kcal, whites.protein_g, whites.fat_g, whites.carbs_g) == (
        Decimal("52"), Decimal("10.9"), Decimal("0.17"), Decimal("0.73")
    )


def test_batch10_ingredients_render_slovak_forms():
    title_forms = _slovak_title_forms()

    for ingredient_id, expected in WAVE2_BATCH10_RENDER_FORMS.items():
        quantity, reference, genitive, instrumental = expected
        assert _QUANTITY_NAMES[ingredient_id] == quantity
        assert _REFERENCE_NAMES[ingredient_id] == reference
        assert title_forms[ingredient_id] == {
            "genitive": genitive,
            "instrumental": instrumental,
        }
        assert reference in _EXTRA_INGREDIENT_FORMS[ingredient_id]


def test_egg_white_forms_never_claim_a_bare_white(catalog):
    # Existing recipes say „kým bielok stuhne“ about a whole egg, so a bare
    # „bielok“ or „bielky“ must not be read as the liquid egg-white product.
    whites = catalog.by_id("egg_white")
    forms = {
        whites.name,
        *whites.synonyms,
        _QUANTITY_NAMES["egg_white"],
        *_EXTRA_INGREDIENT_FORMS["egg_white"],
    }
    assert not forms & {"bielok", "bielky", "bielkov"}
    assert {tag.value for tag in whites.diet_tags} == {"vegetarian"}
    assert "egg" in whites.allergens
    assert catalog.resolve("vaječné bielky").id == "egg_white"
    assert catalog.resolve("vajce").id == "egg"


def test_pork_tenderloin_is_not_pork_loin(catalog):
    assert catalog.resolve("bravčová panenka").id == "pork_tenderloin"
    assert catalog.resolve("bravčové karé").id == "pork_loin"
    assert catalog.by_id("pork_tenderloin").edible_ratio == Decimal("1")


def test_batch10_purchase_rules(catalog):
    whites = regular_purchase_rule(catalog.by_id("egg_white"), "g")
    pork = regular_purchase_rule(catalog.by_id("pork_tenderloin"), "g")

    assert whites.package == Quantity(Decimal("500"), "g")
    assert whites.pricing_basis == "package"
    assert pork.pricing_basis == "weight"


@pytest.mark.parametrize(
    ("product_name", "unit", "expected_id"),
    (
        ("Bravčová panenka 1 kg", "kg", "pork_tenderloin"),
        ("Bravčová panenka v celku chladená 1 kg", "kg", "pork_tenderloin"),
        ("Panenka bravčová 500 g", "500 g", "pork_tenderloin"),
        ("Vaječné bielky tekuté 500 g", "500 g", "egg_white"),
        ("Tekuté vaječné bielky pasterizované 1 kg", "1 kg", "egg_white"),
    ),
)
def test_batch10_labels_match(catalog, product_name, unit, expected_id):
    matched = match_offers([offer(nazov=product_name, jednotka=unit)], catalog)

    assert [item.ingredient.id for item in matched] == [expected_id]


@pytest.mark.parametrize(
    ("product_name", "unit"),
    (
        ("Bravčová panenka marinovaná 500 g", "500 g"),
        ("Bravčová panenka v slanine 400 g", "400 g"),
        ("Bravčová panenka údená 300 g", "300 g"),
        ("Morčacia panenka 500 g", "500 g"),
        ("Vaječný bielok sušený 200 g", "200 g"),
        ("Vaječné bielky v prášku 150 g", "150 g"),
    ),
)
def test_batch10_lookalikes_fail_closed(catalog, product_name, unit):
    assert match_offers([offer(nazov=product_name, jednotka=unit)], catalog) == ()


def test_whole_eggs_and_pork_loin_keep_their_own_matches(catalog):
    eggs = match_offers(
        [offer(nazov="Vajcia čerstvé M 10 ks", jednotka="10 ks")], catalog
    )
    loin = match_offers(
        [offer(nazov="Bravčové karé bez kosti 1 kg", jednotka="kg")], catalog
    )

    assert [item.ingredient.id for item in eggs] == ["egg"]
    assert [item.ingredient.id for item in loin] == ["pork_loin"]
