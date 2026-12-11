"""Deterministic orchestration of one complete seven-day meal plan."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from math import prod
from typing import Literal, Mapping, Sequence

from .ingredient_catalog import Ingredient, IngredientCatalog, load_ingredient_catalog
from .nutrition import (
    MacroValues,
    NutritionEstimate,
    estimate_recipe_nutrition,
    qualifies_high_protein,
)
from .offer_matcher import match_offers
from .plan_data import (
    DAY_ORDER,
    cooking_days_for_frequency,
    days_covered_by_meal,
    home_ingredients_in,
    leftover_storage_note,
)
from .quantity_math import PantryEntry, Quantity, parse_quantity
from .recipe_catalog import RecipeCatalog, RecipeTemplate, load_recipe_catalog
from .recipe_matcher import (
    RecipeCandidate,
    rank_candidates,
    rank_candidates_reusing_base,
)
from .recipe_renderer import RenderedMeal, build_shopping_list, render_meal


_MAX_CANDIDATES_PER_DAY = 12
_MAX_THREE_DAY_CANDIDATES = 32
_MINIMUM_HIGH_PROTEIN_G = Decimal("30")
_ERROR_SUGGESTIONS = {
    "insufficient_offers": ("add_store", "wait_for_complete_flyer_refresh"),
    "diet_too_strict": ("add_store", "use_standard_mode"),
    "unmeasurable_packages": ("wait_for_complete_flyer_refresh",),
}


class NoCompatiblePlan(RuntimeError):
    """A truthful, actionable failure to assemble the requested full week."""

    def __init__(self, code: str, suggestions: Sequence[str]):
        if code not in _ERROR_SUGGESTIONS:
            raise ValueError(f"unknown deterministic plan error: {code}")
        self.code = code
        self.suggestions = tuple(suggestions)
        super().__init__(code)


@dataclass(frozen=True)
class _SelectedMeal:
    day: str
    candidate: RecipeCandidate
    rendered: RenderedMeal
    adult_nutrition: NutritionEstimate


@dataclass(frozen=True)
class _RankedRenderableMeal:
    candidate: RecipeCandidate
    rendered: RenderedMeal
    adult_nutrition: NutritionEstimate
    required_grams: tuple[tuple[str, Fraction], ...]


@dataclass(frozen=True)
class _PantryDayRanking:
    bounded_identity: tuple[tuple[object, ...], ...]
    candidates: tuple[_RankedRenderableMeal, ...]


@dataclass(frozen=True)
class _StabilizedPantryState:
    reserve: Mapping[str, Fraction]
    rankings: tuple[_PantryDayRanking, ...]


def _raise_no_plan(code: str) -> None:
    raise NoCompatiblePlan(code, _ERROR_SUGGESTIONS[code])


def _grams(quantity: Quantity, ingredient: Ingredient) -> Fraction | None:
    if quantity.unit == "g":
        return Fraction(quantity.amount)
    if quantity.unit == "ml" and ingredient.density_g_per_ml is not None:
        return Fraction(quantity.amount) * Fraction(ingredient.density_g_per_ml)
    if quantity.unit == "piece" and ingredient.grams_per_piece is not None:
        return Fraction(quantity.amount) * Fraction(ingredient.grams_per_piece)
    return None


def _fraction_to_decimal(value: Fraction) -> Decimal:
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
        coefficient = value.numerator * 2 ** (scale - twos) * 5 ** (scale - fives)
        digits = tuple(map(int, str(abs(coefficient))))
        return Decimal((coefficient < 0, digits, -scale))
    return Decimal(value.numerator) / Decimal(value.denominator)


def _pantry_balances(
    pantry: Sequence[PantryEntry], catalog: IngredientCatalog
) -> dict[str, Fraction]:
    balances: dict[str, Fraction] = {}
    for entry in pantry:
        if entry.quantity is None:
            continue
        try:
            ingredient = catalog.by_id(entry.ingredient_id)
        except KeyError:
            continue
        grams = _grams(entry.quantity, ingredient)
        if grams is None or grams <= 0:
            continue
        balances[entry.ingredient_id] = balances.get(
            entry.ingredient_id, Fraction(0)
        ) + grams
    return balances


def _ranking_pantry(
    balances: Mapping[str, Fraction],
    catalog: IngredientCatalog,
    template: RecipeTemplate,
    adults: int,
    children: int,
    covered_days: int,
    required_reserve: Mapping[str, Fraction],
) -> tuple[PantryEntry, ...]:
    required: dict[str, tuple[Fraction, Fraction]] = {}
    optional: dict[str, tuple[Fraction, Fraction]] = {}
    for slot in template.slots:
        current_equivalents = (
            Fraction(adults)
            + Fraction(children) * Fraction(slot.child_factor)
        ) * covered_days
        for ingredient_id in slot.candidates:
            ingredient = catalog.by_id(ingredient_id)
            per_adult = _grams(
                Quantity(slot.amount_per_adult, slot.unit), ingredient
            )
            if per_adult is None:
                continue
            if slot.required:
                normalized, current = required.get(
                    ingredient_id, (Fraction(0), Fraction(0))
                )
                required[ingredient_id] = (
                    normalized + per_adult,
                    current + per_adult * current_equivalents,
                )
            else:
                normalized, current = optional.get(
                    ingredient_id, (Fraction(0), Fraction(0))
                )
                optional[ingredient_id] = (
                    normalized + per_adult,
                    current + per_adult * current_equivalents,
                )

    entries = []
    for ingredient_id in sorted(required.keys() | optional.keys()):
        available = balances.get(ingredient_id, Fraction(0))
        if available <= 0:
            continue
        normalized_required, current_required = required.get(
            ingredient_id, (Fraction(0), Fraction(0))
        )
        normalized_optional, current_optional = optional.get(
            ingredient_id, (Fraction(0), Fraction(0))
        )
        required_available = (
            min(
                normalized_required,
                available * normalized_required / current_required,
            )
            if current_required > 0
            else Fraction(0)
        )
        optional_surplus = max(
            Fraction(0),
            available - required_reserve.get(ingredient_id, Fraction(0)),
        )
        optional_available = (
            min(
                normalized_optional,
                optional_surplus * normalized_optional / current_optional,
            )
            if current_optional > 0
            else Fraction(0)
        )
        normalized_available = required_available + optional_available
        if normalized_available <= 0:
            continue
        ingredient = catalog.by_id(ingredient_id)
        entries.append(
            PantryEntry(
                ingredient_id,
                ingredient.name,
                Quantity(
                    _fraction_to_decimal(normalized_available),
                    "g",
                ),
            )
        )
    return tuple(entries)


def _rank_for_day(
    *,
    templates: Sequence[RecipeTemplate],
    offers,
    balances: Mapping[str, Fraction],
    pantry_driven: bool,
    mode: str,
    seed: str,
    ingredient_catalog: IngredientCatalog,
    adults: int,
    children: int,
    covered_days: int,
    required_reserve: Mapping[str, Fraction],
    recent_families,
    recent_methods,
    recent_template_ids=frozenset(),
) -> tuple[RecipeCandidate, ...]:
    if not pantry_driven:
        if isinstance(templates, tuple) and isinstance(offers, tuple):
            # Without a pantry only the recent-history penalties differ from
            # day to day, so the offer matching is computed once per week.
            return tuple(
                rank_candidates_reusing_base(
                    templates,
                    offers,
                    mode,
                    seed,
                    ingredient_catalog=ingredient_catalog,
                    recent_families=recent_families,
                    recent_methods=recent_methods,
                    recent_template_ids=recent_template_ids,
                )
            )
        return tuple(
            rank_candidates(
                templates,
                offers,
                (),
                mode,
                seed,
                ingredient_catalog=ingredient_catalog,
                recent_families=recent_families,
                recent_methods=recent_methods,
                recent_template_ids=recent_template_ids,
            )
        )

    candidates = []
    for template in templates:
        candidates.extend(
            rank_candidates(
                (template,),
                offers,
                _ranking_pantry(
                    balances,
                    ingredient_catalog,
                    template,
                    adults,
                    children,
                    covered_days,
                    required_reserve,
                ),
                mode,
                seed,
                ingredient_catalog=ingredient_catalog,
                recent_families=recent_families,
                recent_methods=recent_methods,
                recent_template_ids=recent_template_ids,
            )
        )
    return tuple(sorted(candidates, key=lambda item: (-item.score, item.key)))


def _consume_pantry(
    balances: Mapping[str, Fraction], rendered: RenderedMeal
) -> dict[str, Fraction]:
    remaining = dict(balances)
    for item in rendered.ingredients:
        available = remaining.get(item.ingredient.id, Fraction(0))
        required = _grams(item.quantity, item.ingredient)
        if available <= 0 or required is None:
            continue
        remaining[item.ingredient.id] = max(Fraction(0), available - required)
    return remaining


def _adult_serving_nutrition(
    rendered: RenderedMeal,
    *,
    adults: int,
    children: int,
) -> NutritionEstimate:
    lines = []
    for item in rendered.ingredients:
        batch_equivalents = (
            Fraction(adults)
            + Fraction(children) * Fraction(item.slot.child_factor)
        ) * rendered.covered_days
        grams = _grams(item.quantity, item.ingredient)
        if grams is None or batch_equivalents <= 0:
            raise ValueError("Surovina nemá merateľnú dospelú porciu.")
        edible_grams = (
            grams * Fraction(item.ingredient.edible_ratio) / batch_equivalents
        )
        lines.append((item.ingredient, _fraction_to_decimal(edible_grams)))
    return estimate_recipe_nutrition(lines, adult_servings=Decimal("1"))


def _candidate_identity(candidate: RecipeCandidate) -> tuple[object, ...]:
    return (
        candidate.template.id,
        candidate.key,
        tuple(
            (
                selection.slot.key,
                selection.ingredient.id,
                "" if selection.offer is None else selection.offer.offer_key,
                (
                    None
                    if selection.pantry is None
                    else (
                        str(selection.pantry.amount),
                        selection.pantry.unit,
                    )
                ),
            )
            for selection in candidate.selections
        ),
    )


def _ranked_renderable_for_day(
    *,
    day: str,
    coverage: int,
    templates: Sequence[RecipeTemplate],
    offers,
    balances: Mapping[str, Fraction],
    mode: str,
    seed: str,
    week: str,
    adults: int,
    children: int,
    ingredient_catalog: IngredientCatalog,
    recent_families: Sequence[str],
    recent_methods: Sequence[str],
    recent_template_ids: frozenset[str] = frozenset(),
    required_reserve: Mapping[str, Fraction],
    pantry_driven: bool = True,
) -> _PantryDayRanking:
    ranked = _rank_for_day(
        templates=templates,
        offers=offers,
        balances=balances,
        pantry_driven=pantry_driven,
        mode=mode,
        seed=f"{seed}:{week}:{day}",
        ingredient_catalog=ingredient_catalog,
        adults=adults,
        children=children,
        covered_days=coverage,
        required_reserve=required_reserve,
        recent_families=recent_families,
        recent_methods=recent_methods,
        recent_template_ids=recent_template_ids,
    )
    # A three-day batch is harder to render. Do not let a dozen unrenderable
    # top-ranked matches hide the first genuinely different weekday meal.
    candidate_limit = (
        _MAX_THREE_DAY_CANDIDATES if coverage == 3 else _MAX_CANDIDATES_PER_DAY
    )
    bounded = ranked[:candidate_limit]
    if day == "NE":
        # A longer roast or stew fits Sunday better than a quick egg dish.
        # Soups and salads remain fallbacks when no main dish is possible.
        priority = lambda item: (
            item.template.method != "oven" or item.template.minutes < 60,
            item.template.method not in {"pot", "one_pot"} or item.template.minutes < 60,
            item.template.method != "oven" or item.template.minutes < 45,
            item.template.method not in {"pot", "one_pot"} or item.template.minutes < 45,
            item.template.method in {"soup", "salad"},
            -item.score,
            -item.template.minutes,
            item.key,
        )
    else:
        priority = lambda item: (
            item.template.minutes >= 45,
            item.template.method == "oven",
            -item.score,
            item.template.minutes,
            item.key,
        )
    bounded = tuple(sorted(bounded, key=priority))
    candidates = []
    for candidate in bounded:
        try:
            rendered = render_meal(
                candidate,
                adults=adults,
                children=children,
                covered_days=coverage,
            )
            adult_nutrition = _adult_serving_nutrition(
                rendered,
                adults=adults,
                children=children,
            )
        except (TypeError, ValueError):
            continue
        if (
            mode == "high_protein"
            and (
                adult_nutrition.serving.protein_g < _MINIMUM_HIGH_PROTEIN_G
                or not qualifies_high_protein(adult_nutrition)
            )
        ):
            continue

        required: dict[str, Fraction] = {}
        for item in rendered.ingredients:
            if not item.slot.required:
                continue
            grams = _grams(item.quantity, item.ingredient)
            if grams is None:
                break
            required[item.ingredient.id] = (
                required.get(item.ingredient.id, Fraction(0)) + grams
            )
        else:
            candidates.append(
                _RankedRenderableMeal(
                    candidate,
                    rendered,
                    adult_nutrition,
                    tuple(sorted(required.items())),
                )
            )

    return _PantryDayRanking(
        tuple(_candidate_identity(candidate) for candidate in bounded),
        tuple(candidates),
    )


def _required_reserve_envelope(
    rankings: Sequence[_PantryDayRanking],
) -> dict[str, Fraction]:
    reserve: dict[str, Fraction] = {}
    for ranking in rankings:
        daily_maximum: dict[str, Fraction] = {}
        for ranked in ranking.candidates:
            for ingredient_id, grams in ranked.required_grams:
                daily_maximum[ingredient_id] = max(
                    daily_maximum.get(ingredient_id, Fraction(0)),
                    grams,
                )
        for ingredient_id in sorted(daily_maximum):
            reserve[ingredient_id] = (
                reserve.get(ingredient_id, Fraction(0))
                + daily_maximum[ingredient_id]
            )
    return reserve


def _reserve_convergence_bound(
    *,
    days: Sequence[str],
    templates: Sequence[RecipeTemplate],
    mode: str,
) -> int:
    compatible = tuple(
        template
        for template in templates
        if template.active and mode in template.modes
    )
    ingredient_ids = {
        ingredient_id
        for template in compatible
        for slot in template.slots
        if slot.required
        for ingredient_id in slot.candidates
    }
    required_variants = sum(
        prod(
            len(slot.candidates)
            for slot in template.slots
            if slot.required
        )
        for template in compatible
    )
    if not ingredient_ids or not days:
        return 2

    envelope_values_per_ingredient = (required_variants + 1) ** len(days)
    strict_reserve_increases = len(ingredient_ids) * (
        envelope_values_per_ingredient - 1
    )
    return strict_reserve_increases + 2


def _stabilized_pantry_state(
    *,
    days: Sequence[str],
    frequency: int,
    templates: Sequence[RecipeTemplate],
    offers,
    balances: Mapping[str, Fraction],
    mode: str,
    seed: str,
    week: str,
    adults: int,
    children: int,
    ingredient_catalog: IngredientCatalog,
    recent_families: Sequence[str],
    recent_methods: Sequence[str],
    recent_template_ids: frozenset[str] = frozenset(),
) -> _StabilizedPantryState:
    reserve: dict[str, Fraction] = {}
    previous_identity = None
    convergence_bound = _reserve_convergence_bound(
        days=days,
        templates=templates,
        mode=mode,
    )
    iteration = 0
    while iteration < convergence_bound:
        iteration += 1
        rankings = tuple(
            _ranked_renderable_for_day(
                day=day,
                coverage=days_covered_by_meal(frequency, day),
                templates=templates,
                offers=offers,
                balances=balances,
                mode=mode,
                seed=seed,
                week=week,
                adults=adults,
                children=children,
                ingredient_catalog=ingredient_catalog,
                recent_families=recent_families,
                recent_methods=recent_methods,
                recent_template_ids=recent_template_ids,
                required_reserve=reserve,
            )
            for day in days
        )
        identity = tuple(ranking.bounded_identity for ranking in rankings)
        envelope = _required_reserve_envelope(rankings)
        updated_reserve = {
            ingredient_id: max(
                reserve.get(ingredient_id, Fraction(0)),
                envelope.get(ingredient_id, Fraction(0)),
            )
            for ingredient_id in sorted(reserve.keys() | envelope.keys())
        }
        if updated_reserve == reserve and identity == previous_identity:
            return _StabilizedPantryState(dict(reserve), rankings)
        reserve = updated_reserve
        previous_identity = identity

    _raise_no_plan("insufficient_offers")


def _has_unmeasurable_rows(rows: Sequence[Mapping[str, object]]) -> bool:
    for row in rows:
        try:
            parse_quantity(row["jednotka"])
        except (KeyError, TypeError, ValueError):
            return True
    return False


def _failure_code(
    *, mode: str, selected_rows: Sequence[Mapping[str, object]], matched_count: int
) -> str:
    if matched_count == 0 and _has_unmeasurable_rows(selected_rows):
        return "unmeasurable_packages"
    if mode != "standard":
        return "diet_too_strict"
    return "insufficient_offers"


def _primary_protein_id(candidate: RecipeCandidate) -> str | None:
    protein_rows = tuple(
        selection
        for selection in candidate.selections
        if selection.slot.required and selection.slot.role == "protein"
    )
    if not protein_rows:
        return None
    main_rows = tuple(
        selection for selection in protein_rows if selection.slot.use == "main"
    )
    return (main_rows or protein_rows)[0].ingredient.id


def _primary_starch_id(candidate: RecipeCandidate) -> str | None:
    starch_rows = tuple(
        selection
        for selection in candidate.selections
        if selection.slot.required and selection.slot.role == "starch"
    )
    if not starch_rows:
        return None
    main_rows = tuple(
        selection for selection in starch_rows if selection.slot.use == "main"
    )
    return (main_rows or starch_rows)[0].ingredient.id


def _template_main_starches(
    recipes: RecipeCatalog, template_id: str | None
) -> frozenset[str]:
    """Return the staple a template is built around, by its catalog slots."""
    if template_id is None:
        return frozenset()
    template = next(
        (item for item in recipes.all() if item.id == template_id), None
    )
    if template is None:
        return frozenset()
    starch_slots = tuple(
        slot for slot in template.slots
        if slot.required and slot.role == "starch"
    )
    main_slots = tuple(slot for slot in starch_slots if slot.use == "main")
    chosen = (main_slots or starch_slots)[:1]
    return frozenset(
        candidate for slot in chosen for candidate in slot.candidates
    )


def _prefer_an_unused_starch(
    ranked_candidates: Sequence[_RankedRenderableMeal],
    used_starches: frozenset[str],
) -> tuple[_RankedRenderableMeal, ...]:
    if not used_starches:
        return tuple(ranked_candidates)
    fresh = tuple(
        item for item in ranked_candidates
        if _primary_starch_id(item.candidate) not in used_starches
    )
    repeated = tuple(
        item for item in ranked_candidates
        if _primary_starch_id(item.candidate) in used_starches
    )
    return (*fresh, *repeated)


def _weekday_variety_order(
    ranked_candidates: Sequence[_RankedRenderableMeal],
    used_starches: frozenset[str],
) -> tuple[_RankedRenderableMeal, ...]:
    """Vary the weekday staple without spending the festive meal before Sunday."""
    main_dishes = tuple(
        item for item in ranked_candidates
        if item.candidate.template.minutes < 60
        and item.candidate.template.method not in {"soup", "salad"}
    )
    light_dishes = tuple(
        item for item in ranked_candidates
        if item.candidate.template.minutes < 60
        and item.candidate.template.method in {"soup", "salad"}
    )
    long_cooking = tuple(
        item for item in ranked_candidates
        if item.candidate.template.minutes >= 60
    )
    return (
        *_prefer_an_unused_starch(main_dishes, used_starches),
        *_prefer_an_unused_starch(light_dishes, used_starches),
        *_prefer_an_unused_starch(long_cooking, used_starches),
    )


def _prefer_a_different_primary_protein(
    ranked_candidates: Sequence[_RankedRenderableMeal],
    previous_protein: str | None,
) -> tuple[_RankedRenderableMeal, ...]:
    if previous_protein is None:
        return tuple(ranked_candidates)
    different = tuple(
        item
        for item in ranked_candidates
        if _primary_protein_id(item.candidate) != previous_protein
    )
    repeated = tuple(
        item
        for item in ranked_candidates
        if _primary_protein_id(item.candidate) == previous_protein
    )
    return (*different, *repeated)


def _select_week(
    *,
    days: Sequence[str],
    frequency: int,
    templates,
    offers,
    pantry: Sequence[PantryEntry],
    pantry_driven: bool,
    mode: str,
    seed: str,
    week: str,
    adults: int,
    children: int,
    ingredient_catalog: IngredientCatalog,
    recent_template_ids: frozenset[str] = frozenset(),
    opening_avoid_starches: frozenset[str] = frozenset(),
) -> tuple[_SelectedMeal, ...] | None:
    initial_balances = (
        _pantry_balances(pantry, ingredient_catalog) if pantry_driven else {}
    )

    available_methods = set()
    available_families = set()
    for index, day in enumerate(days):
        coverage = days_covered_by_meal(frequency, day)
        stabilized = (
            _stabilized_pantry_state(
                days=days[index:],
                frequency=frequency,
                templates=templates,
                offers=offers,
                balances=initial_balances,
                mode=mode,
                seed=seed,
                week=week,
                adults=adults,
                children=children,
                ingredient_catalog=ingredient_catalog,
                recent_families=(),
                recent_methods=(),
                recent_template_ids=recent_template_ids,
            )
            if pantry_driven
            else None
        )
        if stabilized is not None:
            renderable = stabilized.rankings[0].candidates
        else:
            renderable = _ranked_renderable_for_day(
                day=day,
                coverage=coverage,
                templates=templates,
                offers=offers,
                balances=initial_balances,
                mode=mode,
                seed=seed,
                week=week,
                ingredient_catalog=ingredient_catalog,
                adults=adults,
                children=children,
                recent_families=(),
                recent_methods=(),
                recent_template_ids=recent_template_ids,
                required_reserve={},
                pantry_driven=False,
            ).candidates
        available_methods.update(
            item.candidate.template.method for item in renderable
        )
        available_families.update(
            item.candidate.template.family for item in renderable
        )
    # Celý týždeň chce aspoň tri rôzne spôsoby varenia a rodiny jedál; kratší
    # plán (vytvorený neskôr v týždni) ich nemôže mať viac, než má jedál.
    variety_target = min(3, len(days))
    require_three_methods = len(available_methods) >= variety_target
    require_three_families = len(available_families) >= variety_target

    def search(
        index: int,
        selected: tuple[_SelectedMeal, ...],
        balances: Mapping[str, Fraction],
    ) -> tuple[_SelectedMeal, ...] | None:
        if index == len(days):
            if require_three_methods and len(
                {item.candidate.template.method for item in selected}
            ) < variety_target:
                return None
            if require_three_families and len(
                {item.candidate.template.family for item in selected}
            ) < variety_target:
                return None
            return selected

        day = days[index]
        coverage = days_covered_by_meal(frequency, day)
        family_history = tuple(
            item.candidate.template.family for item in selected
        )
        method_history = tuple(
            item.candidate.template.method for item in selected
        )
        stabilized = (
            _stabilized_pantry_state(
                days=days[index:],
                frequency=frequency,
                templates=templates,
                offers=offers,
                balances=balances,
                mode=mode,
                seed=seed,
                week=week,
                adults=adults,
                children=children,
                ingredient_catalog=ingredient_catalog,
                recent_families=family_history,
                recent_methods=method_history,
                recent_template_ids=recent_template_ids,
            )
            if pantry_driven
            else None
        )
        if stabilized is not None:
            ranked_candidates = stabilized.rankings[0].candidates
        else:
            ranked_candidates = _ranked_renderable_for_day(
                day=day,
                coverage=coverage,
                templates=templates,
                offers=offers,
                balances=balances,
                mode=mode,
                seed=seed,
                week=week,
                adults=adults,
                children=children,
                ingredient_catalog=ingredient_catalog,
                recent_families=family_history,
                recent_methods=method_history,
                recent_template_ids=recent_template_ids,
                required_reserve={},
                pantry_driven=False,
            ).candidates

        previous_protein = (
            _primary_protein_id(selected[-1].candidate) if selected else None
        )
        used_starches = frozenset(
            starch for item in selected
            if (starch := _primary_starch_id(item.candidate)) is not None
        )
        if index == 0:
            # Last week's opening staple goes to the back of the queue, so
            # the first day of the week does not repeat it every week.
            used_starches = used_starches | opening_avoid_starches
        protein_order = _prefer_a_different_primary_protein(
            ranked_candidates, previous_protein
        )
        if day == "NE":
            variety_order = protein_order
        else:
            variety_order = _weekday_variety_order(protein_order, used_starches)
        for ranked in variety_order:
            candidate = ranked.candidate
            if selected:
                previous = selected[-1].candidate.template
                current = candidate.template
                if (previous.family, previous.method) == (
                    current.family,
                    current.method,
                ):
                    continue
            rendered = ranked.rendered
            adult_nutrition = ranked.adult_nutrition
            if (
                mode == "high_protein"
                and (
                    adult_nutrition.serving.protein_g < _MINIMUM_HIGH_PROTEIN_G
                    or not qualifies_high_protein(adult_nutrition)
                )
            ):
                continue

            result = search(
                index + 1,
                (
                    *selected,
                    _SelectedMeal(day, candidate, rendered, adult_nutrition),
                ),
                (
                    _consume_pantry(balances, rendered)
                    if pantry_driven
                    else balances
                ),
            )
            if result is not None:
                return result
        return None

    return search(0, (), initial_balances)


def _decimal_text(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _macro_payload(value: MacroValues) -> dict[str, str]:
    return {
        "kcal": _decimal_text(value.kcal),
        "protein_g": _decimal_text(value.protein_g),
        "fat_g": _decimal_text(value.fat_g),
        "carbs_g": _decimal_text(value.carbs_g),
    }


def _ingredient_payload(
    item, offer_rows: Mapping[str, Mapping[str, object]]
) -> dict:
    if item.selection.source == "pantry":
        return {"spajza": item.ingredient.name}
    if item.offer is None:
        return {
            "ingredient_id": item.ingredient.id,
            "nazov": item.ingredient.name,
            "davka": item.display_amount,
            "bez_akcie": True,
            "cena_neznama": True,
        }

    try:
        source = offer_rows[item.offer.offer_key]
    except KeyError as exc:
        raise ValueError("Ponuke chýbajú pôvodné verejné údaje.") from exc

    required_grams = _grams(item.quantity, item.ingredient)
    package_grams = _grams(item.offer.package.content, item.ingredient)
    if required_grams is None or package_grams is None or package_grams <= 0:
        raise ValueError("Balenie ponuky nemá merateľnú veľkosť.")
    package_ratio = required_grams / package_grams
    weighted = item.offer.pricing_basis == "weight"
    packages = (
        1
        if weighted
        else -(-package_ratio.numerator // package_ratio.denominator)
    )
    price_multiplier = (
        _fraction_to_decimal(package_ratio)
        if weighted
        else Decimal(packages)
    )
    original = item.offer.original_price
    package = item.offer.package.content
    package_unit = "ks" if package.unit == "piece" else package.unit
    result = {
        "offer_key": item.offer.offer_key,
        "nazov": item.offer.product_name,
        "obchod": item.offer.store,
        "jednotka": f"{_decimal_text(package.amount)} {package_unit}",
        "mnozstvo": packages,
        "davka": item.display_amount,
        "cena": _money(item.offer.sale_price * price_multiplier),
        "povodna": (
            None if original is None else _money(original * price_multiplier)
        ),
        # `cena` je interný náklad množstva použitého v tomto jedle. Vo
        # verejnom riadku pri letáku musí byť vždy explicitná cena za jednu
        # overenú nákupnú jednotku, nikdy pomerná cena receptovej dávky.
        "cena_za_balenie": _money(item.offer.sale_price),
        "povodna_za_balenie": (
            None if original is None else _money(original)
        ),
        "zlava": source.get("zlava") or "",
        "source_url": item.offer.source_url,
        "source_page": source.get("source_page"),
        "valid_from": item.offer.valid_from.isoformat(),
        "valid_to": item.offer.valid_to.isoformat(),
    }
    if weighted:
        result["predaj_na_vahu"] = True
        result["weight_multiplier"] = _decimal_text(price_multiplier)
    if item.offer.loyalty_price is not None:
        result.update({
            "cena_s_kartou_za_balenie": _money(item.offer.loyalty_price),
            "zlava_s_kartou": item.offer.loyalty_discount or "",
            "vernostny_program": item.offer.loyalty_program,
            "minimalny_nakup": (
                None
                if item.offer.loyalty_minimum_basket is None
                else _decimal_text(item.offer.loyalty_minimum_basket).replace(".", ",")
            ),
            "podmienka_s_kartou": item.offer.loyalty_condition,
        })
    return result


def _household_text(adults: int, children: int) -> str:
    parts = []
    if adults:
        word = "dospelý" if adults == 1 else "dospelí" if adults < 5 else "dospelých"
        parts.append(f"{adults} {word}")
    if children:
        word = "dieťa" if children == 1 else "deti" if children < 5 else "detí"
        parts.append(f"{children} {word}")
    return " + ".join(parts)


def _days_word(count: int) -> str:
    return "deň" if count == 1 else "dni" if count < 5 else "dní"


def _slovak_decimal_text(value: Fraction) -> str:
    return _decimal_text(_fraction_to_decimal(value)).replace(".", ",")


def _primary_adult_equivalents(
    item: _SelectedMeal, adults: int, children: int
) -> Fraction:
    slots = item.candidate.template.slots
    primary = next(
        (slot for slot in slots if slot.required and slot.use == "main"),
        next(slot for slot in slots if slot.required),
    )
    return (
        Fraction(adults) + Fraction(children) * Fraction(primary.child_factor)
    ) * item.rendered.covered_days


def _meal_payload(
    item: _SelectedMeal,
    mode: str,
    *,
    adults: int,
    children: int,
    offer_rows: Mapping[str, Mapping[str, object]],
) -> dict:
    template = item.candidate.template
    rendered = item.rendered
    for_whom = _household_text(adults, children)
    if rendered.covered_days > 1:
        for_whom += f" × {rendered.covered_days} {_days_word(rendered.covered_days)}"
    doses = [
        (
            f"{value.offer.product_name} – {value.display_amount}"
            if value.offer is not None
            else (
                f"{value.ingredient.name} – {value.display_amount} zo špajze"
                if value.selection.source == "pantry"
                else f"{value.ingredient.name} – {value.display_amount} · dokúpiť bežne"
            )
        )
        for value in rendered.ingredients
    ]
    allergens = sorted({
        allergen
        for value in rendered.ingredients
        for allergen in value.ingredient.allergens
    })
    recipe = {
        "template_id": rendered.template_id,
        "family": template.family,
        "method": template.method,
        "min": template.minutes,
        "porcie": rendered.portions,
        "pre": for_whom,
        "davky": doses,
        "skontroluj_doma": list(dict.fromkeys((
            *home_ingredients_in(rendered.instructions),
            *rendered.pantry_basics,
        ))),
        "dni": rendered.covered_days,
        "domacnost": {"dospeli": adults, "deti": children},
        "dospely_ekvivalent": _slovak_decimal_text(
            _primary_adult_equivalents(item, adults, children)
        ),
        "poznamka": "Kuchársky odhad na plánovanie nákupu.",
        "kroky": list(rendered.instructions),
        "nutrition": {
            "estimated": item.adult_nutrition.estimated,
            "total": _macro_payload(rendered.nutrition.total),
            "serving": _macro_payload(item.adult_nutrition.serving),
        },
        "allergens": allergens,
    }
    storage = rendered.storage or leftover_storage_note(
        rendered.instructions, rendered.covered_days
    )
    if storage:
        recipe["uchovanie"] = storage
    if mode == "high_protein" and qualifies_high_protein(item.adult_nutrition):
        recipe["high_protein_claim"] = True
    ingredients = [
        _ingredient_payload(value, offer_rows) for value in rendered.ingredients
    ]
    return {
        "den": item.day,
        "nazov": rendered.name,
        "pokryva_dni": rendered.covered_days,
        "recept": recipe,
        "suroviny": ingredients,
    }


def _money(value: Decimal) -> str:
    return format(value, ".2f").replace(".", ",")


def _shopping_totals(shopping: Sequence[Mapping[str, object]]):
    sale_total = Decimal("0")
    regular_total = Decimal("0")
    for group in shopping:
        for row in group["polozky"]:
            if row.get("cena") is None:
                continue
            sale = Decimal(row["cena"].replace(",", "."))
            original = row["povodna"]
            sale_total += sale
            regular_total += (
                sale
                if original is None
                else Decimal(original.replace(",", "."))
            )
    return sale_total, regular_total


def build_deterministic_plan(
    *,
    week: str,
    rows: Sequence[Mapping[str, object]],
    stores: Sequence[str],
    adults: int,
    children: int,
    frequency: Literal[1, 2, 3],
    pantry: Sequence[PantryEntry],
    pantry_driven: bool,
    mode: str,
    seed: str,
    recent_template_ids: Sequence[str] = (),
    ingredient_catalog: IngredientCatalog | None = None,
    recipe_catalog: RecipeCatalog | None = None,
    previous_opening_template_id: str | None = None,
    start_day: str = "PO",
) -> dict:
    """Build one complete deterministic week without network or model calls.

    `start_day` je deň vytvorenia plánu v aktuálnom týždni: plán varí od neho
    do nedele, aby nákup neobsahoval jedlá na dni, ktoré už prešli.
    """
    if frequency not in (1, 2, 3) or isinstance(frequency, bool):
        raise ValueError("frequency must be 1, 2 or 3")
    if (
        isinstance(adults, bool)
        or isinstance(children, bool)
        or not isinstance(adults, int)
        or not isinstance(children, int)
        or adults < 0
        or children < 0
        or adults + children < 1
    ):
        raise ValueError("adults and children must describe at least one person")

    ingredients = ingredient_catalog or load_ingredient_catalog()
    recipes = recipe_catalog or load_recipe_catalog(ingredients)
    selected_stores = frozenset(stores)
    selected_rows = tuple(
        row for row in rows if row["obchod"] in selected_stores
    )
    offer_rows = {str(row["offer_key"]): row for row in selected_rows}
    offers = tuple(match_offers(selected_rows, ingredients))

    if not offers and not pantry_driven:
        _raise_no_plan(
            _failure_code(
                mode=mode,
                selected_rows=selected_rows,
                matched_count=0,
            )
        )

    days = cooking_days_for_frequency(frequency, start_day)
    selected = _select_week(
        days=days,
        frequency=frequency,
        templates=recipes.all(),
        offers=offers,
        pantry=pantry,
        pantry_driven=pantry_driven,
        mode=mode,
        seed=seed,
        week=week,
        adults=adults,
        children=children,
        ingredient_catalog=ingredients,
        recent_template_ids=frozenset(recent_template_ids),
        opening_avoid_starches=_template_main_starches(
            recipes, previous_opening_template_id
        ),
    )
    if selected is None:
        _raise_no_plan(
            _failure_code(
                mode=mode,
                selected_rows=selected_rows,
                matched_count=len(offers),
            )
        )

    if sum(item.rendered.covered_days for item in selected) != (
        len(DAY_ORDER) - DAY_ORDER.index(start_day)
    ):
        _raise_no_plan("insufficient_offers")
    try:
        shopping = build_shopping_list(
            [item.rendered for item in selected], pantry
        )
    except ValueError as exc:
        raise NoCompatiblePlan(
            "unmeasurable_packages",
            _ERROR_SUGGESTIONS["unmeasurable_packages"],
        ) from exc
    sale_total, regular_total = _shopping_totals(shopping)
    unpriced_items = sum(
        1
        for group in shopping
        for row in group["polozky"]
        if row.get("cena_neznama") is True and int(row.get("mnozstvo") or 0) > 0
    )
    return {
        "tyzden": week,
        "jedla": [
            _meal_payload(
                item,
                mode,
                adults=adults,
                children=children,
                offer_rows=offer_rows,
            )
            for item in selected
        ],
        "nakupny_zoznam": shopping,
        "nakup_spolu": _money(sale_total),
        "bezna_cena": _money(regular_total),
        "usetrene": _money(max(Decimal("0"), regular_total - sale_total)),
        "nezapocitane_polozky": unpriced_items,
        "ceny_neuplne": unpriced_items > 0,
        "meta": {
            "engine": "deterministic",
            "library_version": recipes.version,
            "mode": mode,
        },
    }
