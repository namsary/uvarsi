"""Fail-closed recipe compatibility and deterministic candidate ranking."""

from __future__ import annotations

from collections import Counter, OrderedDict
from dataclasses import dataclass, replace
from decimal import Context, Decimal, ROUND_HALF_EVEN
from fractions import Fraction
from functools import lru_cache
from hashlib import sha256
import threading
from typing import Iterable, Literal, Mapping, Sequence

from .ingredient_catalog import DietTag, Ingredient, IngredientCatalog
from .nutrition import estimate_recipe_nutrition, qualifies_high_protein
from .offer_matcher import MatchedOffer
from .quantity_math import PackageSize, PantryEntry, Quantity, purchase_requirement
from .recipe_catalog import IngredientSlot, RecipeTemplate


SCORE_SAVING = 30
SCORE_OFFER_COVERAGE = 20
SCORE_PANTRY_USE = 14
SCORE_STORE_PREFERENCE = 8
PENALTY_PACKAGE_LEFTOVER = 6
PENALTY_UNIT_PRICE = 15
MAX_UNIT_PRICE_EXCESS = Decimal("2")
PENALTY_RECENT_FAMILY = 18
PENALTY_RECENT_METHOD = 12
PENALTY_RECENT_TEMPLATE = 100

_ZERO = Decimal("0")
_ONE = Decimal("1")
_MINIMUM_HIGH_PROTEIN_G = Decimal("30")


@dataclass(frozen=True)
class SlotSelection:
    slot: IngredientSlot
    ingredient: Ingredient
    offer: MatchedOffer | None
    pantry: Quantity | None

    @property
    def source(self) -> Literal["offer", "pantry", "regular"]:
        if self.offer is not None:
            return "offer"
        if self.pantry is not None and self.pantry.amount >= self.slot.amount_per_adult:
            return "pantry"
        return "regular"


@dataclass(frozen=True)
class RecipeCandidate:
    template: RecipeTemplate
    selections: Sequence[SlotSelection]
    score: Decimal
    key: str


def _decimal_from_fraction(value: Fraction) -> Decimal:
    denominator = value.denominator
    twos = 0
    fives = 0
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    if denominator == 1:
        scale = max(twos, fives)
        coefficient = value.numerator
        coefficient *= 2 ** (scale - twos)
        coefficient *= 5 ** (scale - fives)
        digits = tuple(map(int, str(abs(coefficient))))
        return Decimal((coefficient < 0, digits, -scale))

    integer_digits = max(
        1,
        len(str(abs(value.numerator))) - len(str(value.denominator)) + 1,
    )
    context = Context(prec=integer_digits + 64, rounding=ROUND_HALF_EVEN)
    return context.divide(Decimal(value.numerator), Decimal(value.denominator))


def _ratio(numerator: Decimal, denominator: Decimal) -> Decimal:
    if denominator <= _ZERO:
        return _ZERO
    value = _decimal_from_fraction(Fraction(numerator) / Fraction(denominator))
    return min(_ONE, max(_ZERO, value))


def _multiply(left: Decimal, right: Decimal) -> Decimal:
    return _decimal_from_fraction(Fraction(left) * Fraction(right))


def _quantity_in_unit(
    quantity: Quantity, target_unit: str, ingredient: Ingredient
) -> Quantity | None:
    if quantity.unit == target_unit:
        return quantity

    if quantity.unit == "g":
        grams = quantity.amount
    elif quantity.unit == "ml" and ingredient.density_g_per_ml is not None:
        grams = _multiply(quantity.amount, ingredient.density_g_per_ml)
    elif quantity.unit == "piece" and ingredient.grams_per_piece is not None:
        grams = _multiply(quantity.amount, ingredient.grams_per_piece)
    else:
        return None

    if target_unit == "g":
        amount = grams
    elif target_unit == "ml" and ingredient.density_g_per_ml is not None:
        amount = _decimal_from_fraction(
            Fraction(grams) / Fraction(ingredient.density_g_per_ml)
        )
    elif target_unit == "piece" and ingredient.grams_per_piece is not None:
        amount = _decimal_from_fraction(
            Fraction(grams) / Fraction(ingredient.grams_per_piece)
        )
    else:
        return None
    return Quantity(amount, target_unit)


def _diet_compatible(ingredient: Ingredient, mode: str) -> bool:
    if mode == "vegan":
        return DietTag.VEGAN in ingredient.diet_tags
    if mode == "vegetarian":
        return DietTag.VEGETARIAN in ingredient.diet_tags
    return True


def _ingredient_index(
    offers: Sequence[MatchedOffer],
    ingredient_catalog: IngredientCatalog | Mapping[str, Ingredient] | None,
) -> dict[str, Ingredient]:
    if ingredient_catalog is not None:
        values = (
            ((item.id, item) for item in ingredient_catalog.all())
            if isinstance(ingredient_catalog, IngredientCatalog)
            else ingredient_catalog.items()
        )
        return {
            ingredient_id: ingredient
            for ingredient_id, ingredient in values
            if isinstance(ingredient, Ingredient)
            and ingredient_id == ingredient.id
        }

    result: dict[str, Ingredient] = {}
    ambiguous = set()
    for offer in offers:
        ingredient = offer.ingredient
        previous = result.get(ingredient.id)
        if previous is not None and previous != ingredient:
            ambiguous.add(ingredient.id)
            continue
        result[ingredient.id] = ingredient
    for ingredient_id in ambiguous:
        result.pop(ingredient_id, None)
    return result


def _pantry_balances(
    entries: Sequence[PantryEntry], ingredients: dict[str, Ingredient]
) -> dict[str, Decimal]:
    amounts: dict[str, Fraction] = {}
    for entry in entries:
        ingredient = ingredients.get(entry.ingredient_id)
        if ingredient is None or entry.quantity is None:
            continue
        converted = _quantity_in_unit(entry.quantity, "g", ingredient)
        if converted is not None and converted.amount > _ZERO:
            amounts[entry.ingredient_id] = amounts.get(
                entry.ingredient_id, Fraction(0)
            ) + Fraction(converted.amount)
    return {
        ingredient_id: _decimal_from_fraction(amount)
        for ingredient_id, amount in amounts.items()
    }


def _pantry_quantity(
    balances: dict[str, Decimal], slot: IngredientSlot, ingredient: Ingredient
) -> Quantity | None:
    available_grams = balances.get(ingredient.id)
    if available_grams is None or available_grams <= _ZERO:
        return None
    available = _quantity_in_unit(
        Quantity(available_grams, "g"), slot.unit, ingredient
    )
    if available is None:
        return None
    return Quantity(min(available.amount, slot.amount_per_adult), slot.unit)


def _consume_pantry(
    balances: dict[str, Decimal], selection: SlotSelection
) -> None:
    if selection.pantry is None:
        return
    used = _quantity_in_unit(
        selection.pantry, "g", selection.ingredient
    )
    if used is None:
        return
    remaining = Fraction(balances[selection.ingredient.id]) - Fraction(used.amount)
    if remaining < 0:
        raise ValueError("pantry allocation cannot be negative")
    balances[selection.ingredient.id] = _decimal_from_fraction(remaining)


def _offer_leftover_ratio(
    slot: IngredientSlot,
    ingredient: Ingredient,
    selected_offer: MatchedOffer,
    pantry: Quantity | None,
) -> tuple[Decimal, Decimal] | None:
    package = _quantity_in_unit(
        selected_offer.package.content, slot.unit, ingredient
    )
    if package is None:
        return None
    available = pantry or Quantity(_ZERO, slot.unit)
    missing = max(_ZERO, slot.amount_per_adult - available.amount)
    if selected_offer.pricing_basis == "weight":
        if missing == _ZERO:
            return _ZERO, _ZERO
        return _ZERO, _ratio(missing, package.amount)
    requirement = purchase_requirement(
        Quantity(slot.amount_per_adult, slot.unit),
        available,
        PackageSize(package),
    )
    if requirement.packages == 0:
        return _ZERO, _ZERO
    return (
        _ratio(requirement.leftover.amount, requirement.to_buy.amount),
        Decimal(requirement.packages),
    )


def _saving_ratio(offer: MatchedOffer) -> Decimal:
    original = offer.original_price
    if (
        not offer.sale_price.is_finite()
        or offer.sale_price < _ZERO
        or original is None
        or not original.is_finite()
        or original <= _ZERO
        or offer.sale_price >= original
    ):
        return _ZERO
    return _ratio(original - offer.sale_price, original)


def _selection_value(
    slot: IngredientSlot,
    ingredient: Ingredient,
    selected_offer: MatchedOffer | None,
    pantry: Quantity | None,
) -> Decimal:
    required = slot.amount_per_adult
    pantry_ratio = _ZERO if pantry is None else _ratio(pantry.amount, required)
    value = pantry_ratio * SCORE_PANTRY_USE
    if selected_offer is None:
        return value
    leftover = _offer_leftover_ratio(
        slot, ingredient, selected_offer, pantry
    )
    if leftover is None:
        return value
    leftover_ratio, packages = leftover
    if packages == 0:
        return value
    return (
        value
        + _saving_ratio(selected_offer) * SCORE_SAVING
        + SCORE_OFFER_COVERAGE
        + SCORE_STORE_PREFERENCE
        - leftover_ratio * PENALTY_PACKAGE_LEFTOVER
    )


def _best_offer(
    slot: IngredientSlot,
    ingredient: Ingredient,
    offers: Sequence[MatchedOffer],
    pantry: Quantity | None,
) -> MatchedOffer | None:
    if pantry is not None and pantry.amount >= slot.amount_per_adult:
        return None
    compatible = []
    for candidate in offers:
        if candidate.ingredient.id != ingredient.id:
            continue
        leftover = _offer_leftover_ratio(slot, ingredient, candidate, pantry)
        if leftover is None or leftover[1] == 0:
            continue
        compatible.append((candidate, leftover[1]))
    if not compatible:
        return None
    unit_prices = {
        candidate.offer_key: _unit_price(slot, ingredient, candidate)
        for candidate, _packages in compatible
    }
    known = [price for price in unit_prices.values() if price is not None]
    cheapest = min(known) if known else None

    def unit_price_penalty(candidate: MatchedOffer) -> Decimal:
        # Zľava v % a zvyšok balenia sa rátajú na porciu jedného dospelého,
        # takže malé drahé balenie (24 × 250 g za 28,56 €) porazilo kilo za
        # 2,29 €. Cena za kg/l/ks preto vstupuje do výberu (beta test B3).
        price = unit_prices.get(candidate.offer_key)
        if price is None or cheapest is None or cheapest <= _ZERO:
            return _ZERO
        excess = min(price / cheapest - 1, MAX_UNIT_PRICE_EXCESS)
        return excess * PENALTY_UNIT_PRICE

    return min(
        compatible,
        key=lambda item: (
            -(
                _selection_value(slot, ingredient, item[0], pantry)
                - unit_price_penalty(item[0])
            ),
            item[0].sale_price * item[1],
            item[0].store,
            item[0].offer_key,
        ),
    )[0]


def _unit_price(
    slot: IngredientSlot, ingredient: Ingredient, offer: MatchedOffer
) -> Decimal | None:
    # Pri predaji na váhu je balením overená 1 kg, takže vzorec platí rovnako.
    package = _quantity_in_unit(offer.package.content, slot.unit, ingredient)
    if package is None or package.amount <= _ZERO or not offer.sale_price.is_finite():
        return None
    return offer.sale_price / package.amount


@lru_cache(maxsize=4096)
def _best_offer_cached(
    slot: IngredientSlot,
    ingredient: Ingredient,
    offers: tuple[MatchedOffer, ...],
    pantry: Quantity | None,
) -> MatchedOffer | None:
    return _best_offer(slot, ingredient, offers, pantry)


def _slot_options(
    slot: IngredientSlot,
    offers_by_ingredient: Mapping[str, Sequence[MatchedOffer]],
    pantry_balances: dict[str, Decimal],
    ingredients: dict[str, Ingredient],
    mode: str,
    *,
    allow_regular: bool = False,
) -> tuple[SlotSelection, ...]:
    options = []
    for ingredient_id in sorted(slot.candidates):
        ingredient = ingredients.get(ingredient_id)
        if ingredient is None or not _diet_compatible(ingredient, mode):
            continue
        pantry = _pantry_quantity(pantry_balances, slot, ingredient)
        ingredient_offers = tuple(offers_by_ingredient.get(ingredient_id, ()))
        try:
            selected_offer = _best_offer_cached(
                slot, ingredient, ingredient_offers, pantry
            )
        except TypeError:
            selected_offer = _best_offer(
                slot, ingredient, ingredient_offers, pantry
            )
        pantry_covers_slot = (
            pantry is not None and pantry.amount >= slot.amount_per_adult
        )
        if not pantry_covers_slot and selected_offer is None and not allow_regular:
            continue
        options.append(
            SlotSelection(
                slot=slot,
                ingredient=ingredient,
                offer=selected_offer,
                pantry=pantry,
            )
        )
    return tuple(
        sorted(
            options,
            key=lambda item: (
                -_selection_value(
                    item.slot, item.ingredient, item.offer, item.pantry
                ),
                item.ingredient.id,
                "" if item.offer is None else item.offer.offer_key,
            ),
        )
    )


def _allocate_required_slots(
    slots: Sequence[tuple[int, IngredientSlot]],
    offers_by_ingredient: Mapping[str, Sequence[MatchedOffer]],
    pantry_balances: dict[str, Decimal],
    ingredients: dict[str, Ingredient],
    mode: str,
    *,
    allow_regular: bool = False,
) -> tuple[dict[int, SlotSelection], dict[str, Decimal]] | None:
    if not slots:
        return {}, pantry_balances

    slot_index, slot = slots[0]
    for selection in _slot_options(
        slot,
        offers_by_ingredient,
        pantry_balances,
        ingredients,
        mode,
        allow_regular=allow_regular,
    ):
        remaining = dict(pantry_balances)
        _consume_pantry(remaining, selection)
        allocated = _allocate_required_slots(
            slots[1:],
            offers_by_ingredient,
            remaining,
            ingredients,
            mode,
            allow_regular=allow_regular,
        )
        if allocated is None:
            continue
        selections, final_balances = allocated
        return {slot_index: selection, **selections}, final_balances
    return None


def _candidate_score(selections: Sequence[SlotSelection], slot_count: int) -> Decimal:
    offer_rows = []
    pantry_total = _ZERO
    leftover_total = _ZERO
    for selection in selections:
        required = selection.slot.amount_per_adult
        if selection.pantry is not None:
            pantry_total += _ratio(selection.pantry.amount, required)
        if selection.offer is None:
            continue
        leftover = _offer_leftover_ratio(
            selection.slot,
            selection.ingredient,
            selection.offer,
            selection.pantry,
        )
        if leftover is None or leftover[1] == 0:
            continue
        leftover_ratio, packages = leftover
        offer_rows.append((selection.offer, packages))
        leftover_total += leftover_ratio

    denominator = Decimal(slot_count)
    offer_coverage = _ratio(Decimal(len(offer_rows)), denominator)
    pantry_use = _ratio(pantry_total, denominator)

    if offer_rows:
        stores = Counter(item.store for item, _ in offer_rows)
        store_preference = _ratio(
            Decimal(max(stores.values())), Decimal(len(offer_rows))
        )
        leftover_ratio = _ratio(leftover_total, Decimal(len(offer_rows)))
    else:
        store_preference = _ZERO
        leftover_ratio = _ZERO

    original_total = Fraction(0)
    saving_total = Fraction(0)
    for selected_offer, price_multiplier in offer_rows:
        original = selected_offer.original_price
        if (
            original is None
            or not original.is_finite()
            or original <= _ZERO
            or not selected_offer.sale_price.is_finite()
            or selected_offer.sale_price < _ZERO
            or selected_offer.sale_price >= original
        ):
            continue
        original_total += Fraction(original) * Fraction(price_multiplier)
        saving_total += Fraction(
            original - selected_offer.sale_price
        ) * Fraction(price_multiplier)
    saving = (
        _ZERO
        if original_total == 0
        else _ratio(
            _decimal_from_fraction(saving_total),
            _decimal_from_fraction(original_total),
        )
    )

    return (
        saving * SCORE_SAVING
        + offer_coverage * SCORE_OFFER_COVERAGE
        + pantry_use * SCORE_PANTRY_USE
        + store_preference * SCORE_STORE_PREFERENCE
        - leftover_ratio * PENALTY_PACKAGE_LEFTOVER
    )


def _nutrition_per_adult(selections: Sequence[SlotSelection]):
    lines = []
    for selection in selections:
        quantity = Quantity(
            selection.slot.amount_per_adult, selection.slot.unit
        )
        grams = _quantity_in_unit(quantity, "g", selection.ingredient)
        if grams is None:
            return None
        edible_grams = _multiply(grams.amount, selection.ingredient.edible_ratio)
        lines.append((selection.ingredient, edible_grams))
    return estimate_recipe_nutrition(
        lines, adult_servings=_ONE
    )


def _candidate_key(
    seed: str, template: RecipeTemplate, selections: Sequence[SlotSelection]
) -> str:
    offer_keys = ",".join(
        sorted(
            selection.offer.offer_key
            for selection in selections
            if selection.offer is not None
        )
    )
    return sha256(f"{seed}:{template.id}:{offer_keys}".encode()).hexdigest()


def rank_candidates(
    templates: Iterable[RecipeTemplate],
    offers: Iterable[MatchedOffer],
    pantry: Iterable[PantryEntry],
    mode: str,
    seed: str,
    *,
    ingredient_catalog: IngredientCatalog | Mapping[str, Ingredient] | None = None,
    recent_families: Iterable[str] = (),
    recent_methods: Iterable[str] = (),
    recent_template_ids: Iterable[str] = (),
    curated_ids: Iterable[str] = (),
) -> Sequence[RecipeCandidate]:
    """Return compatible candidates ordered by score, curation and stable key."""
    return _penalized_ranking(
        _unpenalized_candidates(
            templates, offers, pantry, mode, seed, ingredient_catalog
        ),
        recent_families=recent_families,
        recent_methods=recent_methods,
        recent_template_ids=recent_template_ids,
        curated_ids=curated_ids,
    )


_BASE_RANKING_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_BASE_RANKING_CACHE_SIZE = 8
_BASE_RANKING_LOCK = threading.Lock()


def rank_candidates_reusing_base(
    templates: tuple[RecipeTemplate, ...],
    offers: tuple[MatchedOffer, ...],
    mode: str,
    seed: str,
    *,
    ingredient_catalog: IngredientCatalog | Mapping[str, Ingredient] | None = None,
    recent_families: Iterable[str] = (),
    recent_methods: Iterable[str] = (),
    recent_template_ids: Iterable[str] = (),
    curated_ids: Iterable[str] = (),
) -> Sequence[RecipeCandidate]:
    """Same result as rank_candidates without a pantry, but reuse the offer
    matching for the same immutable templates, offers and catalog.

    Only the recent-history penalties change from day to day while a week is
    being planned; the expensive slot allocation and scoring do not.
    """
    if not isinstance(templates, tuple) or not isinstance(offers, tuple):
        raise TypeError("templates and offers must be tuples to be reused")
    # The seed only names candidates for stable tie-breaking; the matching
    # itself does not depend on it, so it is left out of the cache key.
    key = (id(templates), id(offers), id(ingredient_catalog), mode)
    with _BASE_RANKING_LOCK:
        entry = _BASE_RANKING_CACHE.get(key)
        if entry is not None and (
            entry[0] is templates
            and entry[1] is offers
            and entry[2] is ingredient_catalog
        ):
            _BASE_RANKING_CACHE.move_to_end(key)
            base = entry[3]
        else:
            base = None
    if base is None:
        base = _unpenalized_candidates(
            templates, offers, (), mode, "", ingredient_catalog
        )
        with _BASE_RANKING_LOCK:
            _BASE_RANKING_CACHE[key] = (templates, offers, ingredient_catalog, base)
            _BASE_RANKING_CACHE.move_to_end(key)
            while len(_BASE_RANKING_CACHE) > _BASE_RANKING_CACHE_SIZE:
                _BASE_RANKING_CACHE.popitem(last=False)
    seeded = tuple(
        replace(
            candidate,
            key=_candidate_key(seed, candidate.template, candidate.selections),
        )
        for candidate in base
    )
    return _penalized_ranking(
        seeded,
        recent_families=recent_families,
        recent_methods=recent_methods,
        recent_template_ids=recent_template_ids,
        curated_ids=curated_ids,
    )


def _penalized_ranking(
    base: Sequence[RecipeCandidate],
    *,
    recent_families: Iterable[str],
    recent_methods: Iterable[str],
    recent_template_ids: Iterable[str],
    curated_ids: Iterable[str],
) -> Sequence[RecipeCandidate]:
    family_history = frozenset(recent_families)
    method_history = frozenset(recent_methods)
    template_history = frozenset(recent_template_ids)
    curated = frozenset(curated_ids)
    candidates = []
    for candidate in base:
        recipe = candidate.template
        score = candidate.score
        if recipe.family in family_history:
            score -= PENALTY_RECENT_FAMILY
        if recipe.method in method_history:
            score -= PENALTY_RECENT_METHOD
        if recipe.id in template_history:
            score -= PENALTY_RECENT_TEMPLATE
        candidates.append(
            candidate if score == candidate.score else replace(candidate, score=score)
        )
    return tuple(
        sorted(
            candidates,
            key=lambda item: (
                -item.score,
                item.template.id not in curated,
                item.key,
            ),
        )
    )


def _unpenalized_candidates(
    templates: Iterable[RecipeTemplate],
    offers: Iterable[MatchedOffer],
    pantry: Iterable[PantryEntry],
    mode: str,
    seed: str,
    ingredient_catalog: IngredientCatalog | Mapping[str, Ingredient] | None,
) -> tuple[RecipeCandidate, ...]:
    offer_rows = tuple(offers)
    offers_by_ingredient: dict[str, list[MatchedOffer]] = {}
    for offer in offer_rows:
        offers_by_ingredient.setdefault(offer.ingredient.id, []).append(offer)
    pantry_entries = tuple(pantry)
    ingredients = _ingredient_index(offer_rows, ingredient_catalog)
    candidates = []

    for recipe in templates:
        if not recipe.active or mode not in recipe.modes:
            continue
        pantry_balances = _pantry_balances(pantry_entries, ingredients)
        required_slots = tuple(
            (index, recipe_slot)
            for index, recipe_slot in enumerate(recipe.slots)
            if recipe_slot.required
        )
        allocated = _allocate_required_slots(
            required_slots,
            offers_by_ingredient,
            pantry_balances,
            ingredients,
            mode,
            allow_regular=recipe.version >= 2,
        )
        if allocated is None:
            continue
        selections_by_index, pantry_balances = allocated

        for index, recipe_slot in enumerate(recipe.slots):
            if recipe_slot.required:
                continue
            options = _slot_options(
                recipe_slot,
                offers_by_ingredient,
                pantry_balances,
                ingredients,
                mode,
            )
            if not options:
                continue
            selection = options[0]
            selections_by_index[index] = selection
            _consume_pantry(pantry_balances, selection)

        selection_rows = tuple(
            selections_by_index[index]
            for index in sorted(selections_by_index)
        )
        if recipe.version >= 2 and not any(
            selection.slot.required
            and selection.slot.use == "main"
            and selection.source in {"offer", "pantry"}
            for selection in selection_rows
        ):
            continue
        if mode == "high_protein":
            nutrition = _nutrition_per_adult(selection_rows)
            if (
                nutrition is None
                or nutrition.serving.protein_g < _MINIMUM_HIGH_PROTEIN_G
                or not qualifies_high_protein(nutrition)
            ):
                continue
        score = _candidate_score(selection_rows, len(recipe.slots))
        candidates.append(
            RecipeCandidate(
                template=recipe,
                selections=selection_rows,
                score=score,
                key=_candidate_key(seed, recipe, selection_rows),
            )
        )
    return tuple(candidates)
