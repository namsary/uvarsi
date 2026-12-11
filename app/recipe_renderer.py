"""Render ranked recipe candidates into exact, cookable Slovak meals."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Context, Decimal, ROUND_CEILING, ROUND_HALF_EVEN, ROUND_HALF_UP
from fractions import Fraction
from functools import lru_cache
import json
from pathlib import Path
from string import Formatter
import re
import unicodedata
from typing import Mapping, Sequence

from .ingredient_catalog import (
    Ingredient,
    load_ingredient_catalog,
    product_family,
    product_family_shared_forms,
)
from .nutrition import NutritionEstimate, estimate_recipe_nutrition
from .plan_data import validate_recipe_language
from .quantity_math import PackageSize, PantryEntry, Quantity, purchase_requirement
from .recipe_catalog import IngredientSlot, PANTRY_BASIC_NAMES
from .recipe_matcher import RecipeCandidate, SlotSelection
from .regular_purchase import regular_purchase_rule


_ONE = Decimal("1")
_THOUSAND = Decimal("1000")
_PAN_BATCH_LIMIT_GRAMS = Decimal("800")
_LARGE_VESSEL_BATCH_LIMIT = Decimal("5000")
_SLOVAK_FORMS_PATH = (
    Path(__file__).with_name("catalog") / "slovak_ingredient_forms.json"
)


@dataclass(frozen=True)
class RenderedIngredient:
    """One selected ingredient with exact and display-only quantities."""

    selection: SlotSelection
    quantity: Quantity
    display_amount: str
    label: str

    @property
    def slot(self) -> IngredientSlot:
        return self.selection.slot

    @property
    def ingredient(self) -> Ingredient:
        return self.selection.ingredient

    @property
    def offer(self):
        return self.selection.offer

    @property
    def pantry(self):
        return self.selection.pantry


@dataclass(frozen=True)
class RenderedMeal:
    """A deterministic meal ready for planning, nutrition, and display."""

    template_id: str
    candidate_key: str
    name: str
    portions: int
    covered_days: int
    ingredients: Sequence[RenderedIngredient]
    pantry_basics: Sequence[str]
    instructions: Sequence[str]
    nutrition: NutritionEstimate
    storage: str | None = None


@dataclass(frozen=True)
class _SlotWording:
    ingredient_id: str
    name: str
    reference_name: str
    amount: str
    cut: str
    water: str | None


@dataclass(frozen=True)
class _AdditionClause:
    sources: tuple[str, ...]
    destination_marker: str | None
    destination: str | None
    follow_up: str | None


# Verified forms used after a displayed quantity. Titles and ingredient labels
# continue to use Ingredient.name unchanged.
_QUANTITY_NAMES: Mapping[str, str] = {
    "chicken_breast": "kuracích pŕs",
    "chicken_thigh": "kuracích stehien",
    "chicken_thigh_meat": "vykosteného kuracieho stehenného mäsa",
    "cinnamon": "mletej škorice",
    "pork_shoulder": "bravčového pliecka bez kosti",
    "pork_mince": "mletého bravčového mäsa",
    "beef_mince": "mletého hovädzieho mäsa",
    "salmon": "lososa",
    "tofu": "tofu",
    "red_lentils": "červenej šošovice",
    "chickpeas": "cíceru",
    "chickpeas_canned": "cíceru",
    "egg": "vajec",
    "cottage_cheese": "cottage cheesu",
    "rice": "ryže",
    "pasta": "cestovín",
    "potato": "zemiakov",
    "bread": "bieleho chleba",
    "bread_dumpling": "kysnutej knedle",
    "zucchini": "cukety",
    "tomato": "paradajok",
    "onion": "cibule",
    "garlic": "cesnaku",
    "carrot": "mrkvy",
    "broccoli": "brokolice",
    "milk": "plnotučného mlieka",
    "cream": "smotany na varenie",
    "hard_cheese": "tvrdého syra",
    "oil": "oleja",
    "salt": "soli",
    "black_pepper": "čierneho korenia",
    "turkey_breast": "morčacích pŕs",
    "white_fish": "filetu z bielej ryby",
    "bell_pepper": "papriky",
    "spinach": "špenátu",
    "peas": "zeleného hrášku",
    "couscous": "kuskusu",
    "barley": "jačmenných krúp",
    "feta": "syra feta",
    "beans": "červenej fazule",
    "beans_canned": "červenej fazule",
    "coconut_milk": "kokosovej smotany",
    "paprika_powder": "mletej papriky",
    "curry_powder": "karí korenia",
    "oregano": "sušeného oregana",
    "thyme": "sušeného tymiánu",
    "parsley": "petržlenovej vňate",
    "egg_noodles": "vaječných rezancov",
    "mushrooms": "bielych šampiňónov",
    "plain_yogurt": "bieleho plnotučného jogurtu",
    "tuna": "tuniaka vo vlastnej šťave",
    "apple": "jabĺk",
    "apple_cider_vinegar": "jablčného octu",
    "beef_chuck": "hovädzieho predného bez kosti",
    "bryndza": "bryndze",
    "butter": "masla",
    "cauliflower": "karfiolu",
    "dill": "kôpru",
    "dry_peas": "suchého poleného hrachu",
    "ham": "varenej šunky",
    "lentils": "šošovice",
    "marjoram": "majoránu",
    "pork_loin": "bravčového karé bez kosti",
    "pumpkin": "tekvice",
    "sauerkraut": "kyslej kapusty",
    "smoked_sausage": "údenej klobásy",
    "bacon": "údenej slaniny",
    "chives": "pažítky",
    "sugar": "kryštálového cukru",
    "wheat_flour": "hladkej pšeničnej múky",
    "white_cabbage": "bielej hlávkovej kapusty",
    "tortilla": "pšeničnej tortilly",
    "soy_sauce": "sójovej omáčky",
    "lettuce": "rímskeho šalátu",
    "lemon": "citróna",
    "basil_pesto": "bazalkového pesta",
    "gnocchi": "zemiakových gnocchi",
    "mozzarella": "mozzarelly",
    "grilling_cheese": "syra na grilovanie",
    "cumin": "mletej rímskej rasce",
    "chili_powder": "mletého čili",
    "bulgur": "bulguru",
    "skyr": "bieleho skyru",
    "sweet_potato": "batatu",
    "turkey_mince": "mletého morčacieho mäsa",
    "cucumber": "šalátovej uhorky",
    "breadcrumbs": "pšeničnej strúhanky",
    "tomato_paste": "paradajkového pretlaku",
    "pickled_cucumber": "sterilizovaných uhoriek",
    "mustard": "plnotučnej horčice",
    "mayonnaise": "majonézy",
    "tartar_sauce": "tatárskej omáčky",
    "poppy_seed": "mletého maku",
    "caraway": "celej rasce",
    "bay_leaf": "bobkového listu",
    "allspice": "celého nového korenia",
    "celeriac": "zeleru",
    "beef_round": "hovädzieho zadného bez kosti",
    "chicken_whole": "celého kurčaťa",
    "chicken_liver": "kuracej pečene",
    "leek": "póru",
    "frankfurters": "párkov",
    "smoked_pork": "údeného bravčového mäsa",
    "savoy_cabbage": "kelu",
    "green_beans": "zelenej fazuľky",
    "white_beans_canned": "bielej fazule",
    "trout": "celých pstruhov",
    "mackerel": "celých makrel",
    "burger_bun": "hamburgerových žemlí",
    "parmesan": "parmezánu",
    "sour_cream": "kyslej smotany",
    "pita": "pita placiek",
    "burger_bun": "hamburgerových žemlí",
    "sweet_corn": "sterilizovanej kukurice",
    "rice_noodles": "ryžových rezancov",
    "olives": "olív bez kôstky",
    "smoked_mackerel": "údenej makrely",
    "turkey_thigh": "morčacieho stehna",
    # Wave 2, batch 5: Slovak classics.
    "chicken_liver": "kuracej pečene",
    "smoked_pork": "údeného bravčového mäsa",
    "pork_ribs": "bravčových rebierok",
    "chicken_drumstick": "kuracích paličiek",
    "duck_leg": "kačacích stehien",
    "quark": "tvarohu",
    # Wave 2, batch 10: high-protein dishes.
    "pork_tenderloin": "bravčovej panenky",
    "egg_white": "vaječných bielkov",
    # Wave 2, batch 9: modern family dishes.
    "ginger": "zázvoru",
    "peanut_butter": "arašidového krému",
    # Wave 2, batch 8: vegetarian and plant-based dishes.
    "eggplant": "baklažánu",
    "buckwheat": "lúpanej pohánky",
}

# Natural direct-object forms used after the ingredient was measured once.
# These keep later cooking steps readable without repeating the quantity.
_REFERENCE_NAMES: Mapping[str, str] = {
    "chicken_breast": "kuracie prsia",
    "chicken_thigh": "kuracie stehná",
    "chicken_thigh_meat": "vykostené kuracie stehenné mäso",
    "cinnamon": "mletá škorica",
    "pork_shoulder": "bravčové pliecko bez kosti",
    "pork_mince": "mleté bravčové mäso",
    "beef_mince": "mleté hovädzie mäso",
    "salmon": "lososa",
    "tofu": "tofu",
    "red_lentils": "červenú šošovicu",
    "chickpeas": "cícer",
    "chickpeas_canned": "cícer",
    "egg": "vajcia",
    "cottage_cheese": "cottage cheese",
    "rice": "ryžu",
    "pasta": "cestoviny",
    "potato": "zemiaky",
    "bread": "biely chlieb",
    "bread_dumpling": "kysnutú knedľu",
    "zucchini": "cuketu",
    "tomato": "paradajky",
    "onion": "cibuľu",
    "garlic": "cesnak",
    "carrot": "mrkvu",
    "broccoli": "brokolicu",
    "milk": "plnotučné mlieko",
    "cream": "smotanu na varenie",
    "hard_cheese": "tvrdý syr",
    "oil": "olej",
    "salt": "soľ",
    "black_pepper": "čierne korenie",
    "turkey_breast": "morčacie prsia",
    "white_fish": "rybu",
    "bell_pepper": "papriku",
    "spinach": "špenát",
    "peas": "zelený hrášok",
    "couscous": "kuskus",
    "barley": "jačmenné krúpy",
    "feta": "syr feta",
    "beans": "červenú fazuľu",
    "beans_canned": "červenú fazuľu",
    "coconut_milk": "kokosovú smotanu",
    "paprika_powder": "mletú papriku",
    "curry_powder": "karí korenie",
    "oregano": "sušené oregano",
    "thyme": "sušený tymián",
    "parsley": "petržlenovú vňať",
    "egg_noodles": "vaječné rezance",
    "mushrooms": "biele šampiňóny",
    "plain_yogurt": "biely plnotučný jogurt",
    "tuna": "tuniaka vo vlastnej šťave",
    "apple": "jablká",
    "apple_cider_vinegar": "jablčný ocot",
    "beef_chuck": "hovädzie predné bez kosti",
    "bryndza": "bryndzu",
    "butter": "maslo",
    "cauliflower": "karfiol",
    "dill": "kôpor",
    "dry_peas": "suchý polený hrach",
    "ham": "varenú šunku",
    "lentils": "šošovicu",
    "marjoram": "majorán",
    "pork_loin": "bravčové karé bez kosti",
    "pumpkin": "tekvicu",
    "sauerkraut": "kyslú kapustu",
    "smoked_sausage": "údenú klobásu",
    "bacon": "údenú slaninu",
    "chives": "pažítku",
    "sugar": "kryštálový cukor",
    "wheat_flour": "hladkú pšeničnú múku",
    "white_cabbage": "bielu hlávkovú kapustu",
    "tortilla": "pšeničnú tortillu",
    "soy_sauce": "sójovú omáčku",
    "lettuce": "rímsky šalát",
    "lemon": "citrón",
    "basil_pesto": "bazalkové pesto",
    "gnocchi": "zemiakové gnocchi",
    "mozzarella": "mozzarellu",
    "grilling_cheese": "syr na grilovanie",
    "cumin": "mletú rímsku rascu",
    "chili_powder": "mleté čili",
    "bulgur": "bulgur",
    "skyr": "biely skyr",
    "sweet_potato": "batat",
    "turkey_mince": "mleté morčacie mäso",
    "cucumber": "šalátovú uhorku",
    "breadcrumbs": "pšeničnú strúhanku",
    "tomato_paste": "paradajkový pretlak",
    "pickled_cucumber": "sterilizované uhorky",
    "mustard": "plnotučnú horčicu",
    "mayonnaise": "majonézu",
    "tartar_sauce": "tatársku omáčku",
    "poppy_seed": "mletý mak",
    "caraway": "celú rascu",
    "bay_leaf": "bobkový list",
    "allspice": "celé nové korenie",
    "celeriac": "zeler",
    "beef_round": "hovädzie zadné bez kosti",
    "chicken_whole": "celé kurča",
    "chicken_liver": "kuraciu pečeň",
    "leek": "pór",
    "frankfurters": "párky",
    "smoked_pork": "údené bravčové mäso",
    "savoy_cabbage": "kel",
    "green_beans": "zelenú fazuľku",
    "white_beans_canned": "bielu fazuľu",
    "trout": "pstruhy",
    "mackerel": "makrely",
    "burger_bun": "hamburgerové žemle",
    "parmesan": "parmezán",
    "sour_cream": "kyslú smotanu",
    "pita": "pita placky",
    "burger_bun": "hamburgerové žemle",
    "sweet_corn": "sterilizovanú kukuricu",
    "rice_noodles": "ryžové rezance",
    "olives": "olivy",
    "smoked_mackerel": "údenú makrelu",
    "turkey_thigh": "morčacie stehno",
    # Wave 2, batch 5: Slovak classics.
    "chicken_liver": "kuraciu pečeň",
    "smoked_pork": "údené bravčové mäso",
    "pork_ribs": "bravčové rebierka",
    "chicken_drumstick": "kuracie paličky",
    "duck_leg": "kačacie stehná",
    "quark": "tvaroh",
    # Wave 2, batch 10: high-protein dishes.
    "pork_tenderloin": "bravčovú panenku",
    "egg_white": "vaječné bielky",
    # Wave 2, batch 9: modern family dishes.
    "ginger": "zázvor",
    "peanut_butter": "arašidový krém",
    # Wave 2, batch 8: vegetarian and plant-based dishes.
    "eggplant": "baklažán",
    "buckwheat": "lúpanú pohánku",
}

# Absorption/one-pot ratios in millilitres of water per gram of dry starch.
# The rendered amount scales with the household and the number of covered days;
# display rounding then turns it into a practical kitchen measure.
_WATER_ML_PER_GRAM: Mapping[str, Decimal] = {
    "rice": Decimal("1.5"),
    "pasta": Decimal("1.67"),
    "red_lentils": Decimal("1.92"),
    "barley": Decimal("3"),
    "couscous": Decimal("1"),
    "bulgur": Decimal("2"),
}

_EXTRA_INGREDIENT_FORMS: Mapping[str, tuple[str, ...]] = {
    "chicken_breast": ("kuracie prsia", "kuracích pŕs"),
    "chicken_thigh": ("kuracie stehná", "kuracích stehien"),
    "chicken_thigh_meat": ("vykostené kuracie stehenné mäso", "vykosteného kuracieho stehenného mäsa"),
    "chickpeas_canned": ("cícer", "cíceru"),
    "beans_canned": ("červená fazuľa", "červenej fazule", "červenú fazuľu"),
    "rice": ("ryža", "ryže", "ryžu"),
    "pasta": ("cestoviny", "cestovín", "cestoviny"),
    "zucchini": ("cuketa", "cukety", "cuketu"),
    "tofu": ("tofu",),
    "carrot": ("mrkva", "mrkvy", "mrkvu"),
    "egg": ("vajce", "vajcia", "vajec", "vajca"),
    "milk": ("plnotučné mlieko", "plnotučného mlieka", "mlieko", "mlieka"),
    "bacon": ("slanina", "slaniny", "slaninu"),
    "bread_dumpling": ("knedľa", "knedle", "knedľu", "knedľou"),
    "chicken_liver": ("pečeň", "pečeňou"),
    "leek": ("póru", "pórom"),
    "frankfurters": ("párkov", "párkami"),
    "smoked_pork": ("údené mäso", "údeného mäsa", "údeným mäsom"),
    "savoy_cabbage": ("kelu", "kelom"),
    "green_beans": ("fazuľka", "fazuľky", "fazuľku", "fazuľkou"),
    "white_beans_canned": ("bielej fazule", "bielu fazuľu", "bielou fazuľou"),
    "burger_bun": ("žemle", "žemlí", "žemľa", "žemľu"),
    "tortilla": ("tortilla", "tortilly", "tortillu", "tortíl", "tortillami"),
    "pita": ("pita", "pity", "pitu", "pite", "pitou", "pita placka", "pita placku"),
    "burger_bun": ("žemle", "žemlí", "žemľa", "žemľu"),
    "sweet_corn": ("kukurica", "kukurice", "kukuricu", "kukuricou"),
    "sour_cream": ("kyslá smotana", "kyslej smotany", "kyslou smotanou"),
    "rice_noodles": ("ryžové rezance", "ryžových rezancov", "ryžovými rezancami"),
    "olives": ("olivy", "olív", "olivami"),
    "smoked_mackerel": ("údená makrela", "údenej makrely", "údenú makrelu", "údenou makrelou", "makrelu", "makrelou"),
    "turkey_thigh": ("morčacie stehno", "morčacieho stehna", "morčacím stehnom", "morčacie stehná"),
    # Wave 2, batch 5: Slovak classics.
    "chicken_liver": ("pečeň", "pečeňou"),
    "smoked_pork": ("údené mäso", "údeného mäsa", "údeným mäsom"),
    "pork_ribs": ("rebierka", "rebierok", "rebierkami"),
    "chicken_drumstick": ("paličky", "paličiek", "paličkami"),
    "duck_leg": ("kačacie stehno", "kačacími stehnami"),
    "quark": ("tvarohom",),
    # Wave 2, batch 10: high-protein dishes.
    "pork_tenderloin": ("panenka", "panenky", "panenku", "panenkou", "bravčovú panenku"),
    "egg_white": ("vaječné bielky", "vaječných bielkov", "vaječnými bielkami"),
    # Wave 2, batch 9: modern family dishes.
    "ginger": ("zázvor", "zázvoru", "zázvorom"),
    "peanut_butter": ("arašidový krém", "arašidového krému", "arašidovým krémom"),
    # Wave 2, batch 8: vegetarian and plant-based dishes.
    "eggplant": ("baklažán", "baklažánu", "baklažánom", "baklažány"),
    "buckwheat": ("pohánka", "pohánky", "pohánku", "pohánkou"),
}

_EXTRA_PANTRY_FORMS: Mapping[str, tuple[str, ...]] = {
    "water": ("voda", "vody", "vodu"),
}

_ALLOWED_IMPERATIVES = frozenset(
    {
        "dochuť",
        "dus",
        "nechaj",
        "nalej",
        "namoč",
        "nakrájaj",
        "odober",
        "odokry",
        "odstav",
        "opeč",
        "opekaj",
        "opláchni",
        "osuš",
        "ošúp",
        "peč",
        "podávaj",
        "posyp",
        "potri",
        "predhrej",
        "prehrievaj",
        "premiešaj",
        "prepláchni",
        "pridaj",
        "prikry",
        "prilej",
        "priprav",
        "prisyp",
        "priveď",
        "rozdeľ",
        "rozdrv",
        "rozlož",
        "rozmixuj",
        "rozohrej",
        "rozšľahaj",
        "sceď",
        "stíš",
        "upeč",
        "uvar",
        "var",
        "vlej",
        "vlož",
        "vmiešaj",
        "vráť",
        "vsyp",
        "vyber",
        "zalej",
        "zohrej",
        "zohrievaj",
    }
)

_GENERIC_STEPS = frozenset(
    {
        "dochuť podľa chuti",
        "podávaj",
        "priprav podľa potreby",
        "priprav podľa chuti",
        "priprav suroviny",
        "spracuj",
        "uprav",
        "uvar jedlo",
        "var do hotova",
    }
)

_COOKING_ACTION = re.compile(
    r"\b(?:dus|opec|opekaj|pec|predhrej|prehrievaj|prived|rozohrej|smaz|"
    r"tepelne\s+uprav|upec|uvar|var|zohrej|zohrievaj)\b"
)
_VESSEL = re.compile(
    r"\b(?:(?:velk\w*|mal\w*)\s+)?(?:hrnc\w*|panvic\w*|pekac\w*|plech\w*|rur\w*|wok\w*|rajnic\w*|misk\w*)\b"
)
_HEAT = re.compile(
    r"(?:\b(?:miernom|strednom|silnom|nizkom|vysokom)\s+ohni\b|"
    r"\d+\s*°\s*c\b)"
)
_TIME = re.compile(
    r"\b\d+(?:[,.]\d+)?\s*(?:sekund(?:u|y)?|minut(?:u|y)?|hodin(?:u|y)?)\b"
)
_DISPLAYED_HEAT = re.compile(
    r"\b(?:na\s+(?:miernom|strednom|silnom|nízkom|vysokom)\s+ohni|"
    r"pri\s+\d+\s*°\s*C)\b",
    re.IGNORECASE,
)
_DISPLAYED_DONENESS = re.compile(r"\bkým\b.+?(?:[.!?]|$)", re.IGNORECASE)
_DONENESS = re.compile(
    r"(?:\bbubl\w*\b|\bdozlatista\b|\bdosklovita\b|\bzlatist\w*\b|"
    r"\bchrumkav\w*\b|\bcira\b|\bciru\b|\bje\s+povrch\s+horuc\w*\b|"
    r"\bleskn\w*\b|\bmakk\w*\b|\b(?:zacne|prestane)\s+parit\b|"
    r"\bvsiakn\w*\b|"
    r"\bprepec\w*\b|\bzmakn\w*\b|\bstuh\w*\b)"
)
_AMOUNT = re.compile(
    r"\b\d+(?:[,.]\d+)?\s*(?:g|kg|ml|l|ks|kus|kusy|kusov|"
    r"polievkov\w*\s+lyzic\w*|cajov\w*\s+lyzic\w*)\b"
)
_PINCH_AMOUNT = re.compile(r"\bstipk\w*\b")
_INGREDIENT_INTRODUCTION = re.compile(
    r"\b(?:nalej|posyp|potri|pridaj|prilej|prisyp|vlej|vloz|vmiesaj|vsyp|zalej)\b"
)
_INGREDIENT_TARGET_START = re.compile(
    r"(?:^|[.!?]\s+)(?:dus|nakrajaj|opec|opekaj|oplachni|osus|osup|pec|"
    r"prehrievaj|preplachni|prived|rozloz|sced|upec|uvar|var|zohrej|zohrievaj)\b"
)
_ADDITION_DESTINATION_MARKERS = (
    ("spolu", "s"),
    ("spolu", "so"),
    ("do",),
    ("k",),
    ("ku",),
    ("s",),
    ("so",),
)
_FOLLOW_UP_TARGET = re.compile(
    r"(?:obsah\s+(?:hrnc\w*|panvic\w*|pekac\w*)|zmes|jedlo|ich|ju|ho)"
)
_FOLLOW_UP_ACTION_CONTEXT = re.compile(
    r"(?:na\s+(?:miernom|strednom|silnom|nizkom|vysokom)\s+ohni\b|"
    r"pri\s+\d+\s*°\s*c\b|do\s+(?:prudkeho\s+)?varu\b)"
)
def _coefficient_and_exponent(value: Decimal) -> tuple[int, int]:
    parts = value.as_tuple()
    coefficient = 0
    for digit in parts.digits:
        coefficient = coefficient * 10 + digit
    if parts.sign:
        coefficient = -coefficient
    return coefficient, parts.exponent


def _from_coefficient(coefficient: int, exponent: int) -> Decimal:
    parts = Decimal(coefficient).as_tuple()
    return Decimal((parts.sign, parts.digits, exponent))


def _multiply_exact(left: Decimal, right: Decimal) -> Decimal:
    left_coefficient, left_exponent = _coefficient_and_exponent(left)
    right_coefficient, right_exponent = _coefficient_and_exponent(right)
    return _from_coefficient(
        left_coefficient * right_coefficient,
        left_exponent + right_exponent,
    )


def _add_exact(left: Decimal, right: Decimal) -> Decimal:
    left_coefficient, left_exponent = _coefficient_and_exponent(left)
    right_coefficient, right_exponent = _coefficient_and_exponent(right)
    exponent = min(left_exponent, right_exponent)
    left_coefficient *= 10 ** (left_exponent - exponent)
    right_coefficient *= 10 ** (right_exponent - exponent)
    return _from_coefficient(left_coefficient + right_coefficient, exponent)


def _shift_exponent(value: Decimal, places: int) -> Decimal:
    coefficient, exponent = _coefficient_and_exponent(value)
    return _from_coefficient(coefficient, exponent + places)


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
        coefficient = value.numerator
        coefficient *= 2 ** (scale - twos)
        coefficient *= 5 ** (scale - fives)
        return _from_coefficient(coefficient, -scale)

    integer_digits = max(
        1,
        len(str(abs(value.numerator))) - len(str(value.denominator)) + 1,
    )
    context = Context(prec=integer_digits + 64, rounding=ROUND_HALF_EVEN)
    return context.divide(Decimal(value.numerator), Decimal(value.denominator))


def _quantity_in_unit(
    quantity: Quantity, target_unit: str, ingredient: Ingredient
) -> Quantity | None:
    if quantity.unit == target_unit:
        return quantity

    if quantity.unit == "g":
        grams = quantity.amount
    elif quantity.unit == "ml" and ingredient.density_g_per_ml is not None:
        grams = _multiply_exact(quantity.amount, ingredient.density_g_per_ml)
    elif quantity.unit == "piece" and ingredient.grams_per_piece is not None:
        grams = _multiply_exact(quantity.amount, ingredient.grams_per_piece)
    else:
        return None

    if target_unit == "g":
        amount = grams
    elif target_unit == "ml" and ingredient.density_g_per_ml is not None:
        amount = _fraction_to_decimal(
            Fraction(grams) / Fraction(ingredient.density_g_per_ml)
        )
    elif target_unit == "piece" and ingredient.grams_per_piece is not None:
        amount = _fraction_to_decimal(
            Fraction(grams) / Fraction(ingredient.grams_per_piece)
        )
    else:
        return None
    return Quantity(amount, target_unit)


def _round_to_step(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).quantize(_ONE, rounding=ROUND_HALF_UP) * step


def _decimal_text(value: Decimal) -> str:
    integral = value.to_integral_value()
    if value == integral:
        return f"{int(integral):,}".replace(",", " ")
    return format(value.normalize(), "f").replace(".", ",")


def _display_amount(quantity: Quantity) -> str:
    amount = quantity.amount
    if quantity.unit == "piece":
        rounded = amount.to_integral_value(rounding=ROUND_CEILING)
        return f"{_decimal_text(rounded)} ks"

    if amount < Decimal("10"):
        step = Decimal("1")
    elif amount < Decimal("100"):
        step = Decimal("5")
    elif amount < _THOUSAND:
        step = Decimal("10")
    else:
        step = Decimal("100")
    rounded = _round_to_step(amount, step)
    if amount > 0 and rounded == 0:
        rounded = Decimal("1")

    if rounded >= _THOUSAND:
        larger = _shift_exponent(rounded, -3)
        unit = "kg" if quantity.unit == "g" else "l"
        return f"{_decimal_text(larger)} {unit}"
    return f"{_decimal_text(rounded)} {quantity.unit}"


def _water_amount(rendered: RenderedIngredient) -> str | None:
    per_adult = rendered.slot.water_ml_per_adult
    if per_adult is not None:
        adult_equivalents = rendered.quantity.amount / rendered.slot.amount_per_adult
        millilitres = _multiply_exact(adult_equivalents, per_adult)
        return _display_amount(Quantity(millilitres, "ml"))
    ratio = _WATER_ML_PER_GRAM.get(rendered.ingredient.id)
    if ratio is None:
        return None
    if rendered.quantity.unit != "g":
        raise ValueError("Pomer vody vyžaduje gramové množstvo suchej suroviny.")
    millilitres = _multiply_exact(rendered.quantity.amount, ratio)
    return _display_amount(Quantity(millilitres, "ml"))


@lru_cache(maxsize=8192)
def _fold(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value.casefold())
    return "".join(
        character
        for character in normalized
        if not unicodedata.combining(character)
    )


_FOLDED_IMPERATIVES = frozenset(_fold(word) for word in _ALLOWED_IMPERATIVES)
_FOLDED_GENERIC_STEPS = frozenset(_fold(value) for value in _GENERIC_STEPS)


@lru_cache(maxsize=4096)
def _phrase_pattern(value: str) -> re.Pattern[str]:
    words = re.findall(r"\w+", _fold(value), re.UNICODE)
    return re.compile(r"(?<!\w)" + r"\s+".join(map(re.escape, words)) + r"(?!\w)")


@lru_cache(maxsize=1)
def _catalog_ingredients() -> tuple[Ingredient, ...]:
    return load_ingredient_catalog().all()


def _ingredient_forms(ingredient: Ingredient) -> tuple[str, ...]:
    forms = {
        ingredient.name,
        _QUANTITY_NAMES.get(ingredient.id, ingredient.name),
        _REFERENCE_NAMES.get(ingredient.id, ingredient.name),
        *_EXTRA_INGREDIENT_FORMS.get(ingredient.id, ()),
    }
    return tuple(sorted(forms))


@lru_cache(maxsize=1)
def _slovak_title_forms() -> Mapping[str, Mapping[str, str]]:
    with _SLOVAK_FORMS_PATH.open(encoding="utf-8") as stream:
        payload = json.load(stream)
    if set(payload) != {"catalog_version", "ingredients"}:
        raise ValueError("Neplatná schéma katalógu slovenských tvarov.")
    if payload["catalog_version"] != 1 or type(payload["ingredients"]) is not dict:
        raise ValueError("Nepodporovaná verzia katalógu slovenských tvarov.")

    known_ids = {ingredient.id for ingredient in _catalog_ingredients()}
    result: dict[str, Mapping[str, str]] = {}
    for ingredient_id, forms in payload["ingredients"].items():
        if ingredient_id not in known_ids or type(forms) is not dict:
            raise ValueError("Neplatná surovina v katalógu slovenských tvarov.")
        if set(forms) != {"genitive", "instrumental"} or any(
            not isinstance(value, str) or not value.strip() for value in forms.values()
        ):
            raise ValueError(
                f"Neplatné slovenské tvary suroviny: {ingredient_id}"
            )
        result[ingredient_id] = dict(forms)
    return result


def _prepositional_case(literal: str, current: str | None) -> str | None:
    for word in re.findall(r"\w+", _fold(literal), re.UNICODE):
        if word in {"s", "so"}:
            current = "instrumental"
        elif word in {"z", "zo"}:
            current = "genitive"
    return current


def _title_name(wording: _SlotWording, grammatical_case: str | None) -> str:
    if grammatical_case is None:
        return wording.name
    forms = _slovak_title_forms().get(wording.ingredient_id)
    if forms is None or grammatical_case not in forms:
        raise ValueError(
            "Chýba slovenský predložkový tvar suroviny: "
            + wording.ingredient_id
        )
    return forms[grammatical_case]


def _quantity_name(rendered: RenderedIngredient) -> str:
    if rendered.quantity.unit == "piece" and rendered.quantity.amount <= _ONE:
        if rendered.ingredient.id == "egg":
            return "vajca"
    return _QUANTITY_NAMES.get(rendered.ingredient.id, rendered.ingredient.name)


def _reference_name(rendered: RenderedIngredient) -> str:
    if (
        rendered.ingredient.id == "egg"
        and rendered.quantity.unit == "piece"
        and rendered.quantity.amount <= _ONE
    ):
        return "vajce"
    return _REFERENCE_NAMES[rendered.ingredient.id]


def _normalize_rendered_text(value: str) -> str:
    value = re.sub(r"\s+", " ", value).strip()
    value = re.sub(r"\s+([,.;:])", r"\1", value)
    # Veta môže začínať surovinou bez množstva („mrkvu nakrájaj…“); každá veta
    # musí začínať veľkým písmenom.
    value = value[:1].upper() + value[1:]
    return re.sub(r"([.!?] )(\w)", lambda m: m.group(1) + m.group(2).upper(), value)


def _portion_form(portions: int) -> str:
    if portions == 1:
        return "porciu"
    if 2 <= portions <= 4:
        return "porcie"
    return "porcií"


def _render_template(
    template: str,
    slots: Mapping[str, _SlotWording],
    portions: int,
    *,
    label: str,
    prepositional_names: bool = False,
    omit_amounts: bool = False,
) -> str:
    chunks = []
    grammatical_case = None
    try:
        parsed = Formatter().parse(template)
        for literal, field, format_spec, conversion in parsed:
            chunks.append(literal)
            if prepositional_names:
                grammatical_case = _prepositional_case(literal, grammatical_case)
            if field is None:
                continue
            if format_spec or conversion:
                raise ValueError(f"nepovolený placeholder: {field}")
            if field == "portions":
                chunks.append(str(portions))
                continue
            parts = field.split(".")
            if len(parts) != 2 or parts[1] not in {
                "name",
                "reference_name",
                "amount",
                "cut",
                "water",
            }:
                raise ValueError(f"nepovolený placeholder: {field}")
            wording = slots.get(parts[0])
            if wording is None:
                raise ValueError(f"neznáma pozícia v placeholderi: {parts[0]}")
            if parts[1] == "amount" and omit_amounts:
                continue
            if parts[1] == "water" and wording.water is None:
                raise ValueError(
                    f"chýba pomer vody pre surovinu: {wording.ingredient_id}"
                )
            if parts[1] == "name" and prepositional_names:
                chunks.append(_title_name(wording, grammatical_case))
            elif (
                parts[1] == "name"
                and (
                    omit_amounts
                    or f"{{{parts[0]}.amount}}" not in template
                )
            ):
                chunks.append(wording.reference_name)
            else:
                chunks.append(str(getattr(wording, parts[1])))
    except (AttributeError, KeyError, ValueError) as exc:
        raise ValueError(f"neplatný placeholder v {label}: {template}") from exc

    result = _normalize_rendered_text("".join(chunks))
    if "{portions}" in template:
        result = re.sub(
            rf"\b{portions}\s+porci(?:a|e|í|u)\b",
            f"{portions} {_portion_form(portions)}",
            result,
        )
    if "{" in result or "}" in result:
        raise ValueError(f"nevyriešený placeholder v {label}: {template}")
    return result


def _validate_inputs(adults: int, children: int, covered_days: int) -> None:
    if (
        isinstance(adults, bool)
        or isinstance(children, bool)
        or not isinstance(adults, int)
        or not isinstance(children, int)
        or adults < 0
        or children < 0
        or adults + children < 1
    ):
        raise ValueError("Počet dospelých a detí musí tvoriť aspoň jednu osobu.")
    if (
        isinstance(covered_days, bool)
        or not isinstance(covered_days, int)
        or not 1 <= covered_days <= 3
    ):
        raise ValueError("Počet pokrytých dní musí byť celé číslo od 1 do 3.")


def _validated_selections(candidate: RecipeCandidate) -> tuple[SlotSelection, ...]:
    template_slots = {slot.key: slot for slot in candidate.template.slots}
    if len(template_slots) != len(candidate.template.slots):
        raise ValueError("Šablóna obsahuje duplicitnú pozíciu suroviny.")

    result = []
    selected_keys = set()
    for selection in candidate.selections:
        slot = template_slots.get(selection.slot.key)
        if slot is None or slot != selection.slot:
            raise ValueError("Vybraná pozícia nezodpovedá šablóne receptu.")
        if slot.key in selected_keys:
            raise ValueError("Recept obsahuje duplicitne vybranú pozíciu.")
        if selection.ingredient.id not in slot.candidates:
            raise ValueError("Vybraná surovina nie je povolená v pozícii receptu.")
        selected_keys.add(slot.key)
        result.append(selection)

    missing = [
        slot.key
        for slot in candidate.template.slots
        if slot.required and slot.key not in selected_keys
    ]
    if missing:
        raise ValueError("Receptu chýba povinná surovina: " + ", ".join(missing))
    return tuple(result)


def _render_ingredient(
    selection: SlotSelection,
    *,
    adults: int,
    children: int,
    covered_days: int,
) -> RenderedIngredient:
    child_equivalents = _multiply_exact(
        Decimal(children), selection.slot.child_factor
    )
    adult_equivalents = _add_exact(Decimal(adults), child_equivalents)
    batch_equivalents = _multiply_exact(adult_equivalents, Decimal(covered_days))
    amount = _multiply_exact(selection.slot.amount_per_adult, batch_equivalents)
    if selection.slot.unit == "piece":
        amount = amount.to_integral_value(rounding=ROUND_CEILING)
    quantity = Quantity(amount, selection.slot.unit)
    display_amount = _display_amount(quantity)
    return RenderedIngredient(
        selection=selection,
        quantity=quantity,
        display_amount=display_amount,
        label=f"{display_amount} · {selection.ingredient.name}",
    )


def _edible_grams(rendered: RenderedIngredient) -> Decimal:
    quantity = rendered.quantity
    ingredient = rendered.ingredient
    if quantity.unit == "g":
        grams = quantity.amount
    elif quantity.unit == "piece":
        if ingredient.grams_per_piece is None:
            raise ValueError(
                f"Surovina {ingredient.name} nemá prepočet kusov na gramy."
            )
        grams = _multiply_exact(quantity.amount, ingredient.grams_per_piece)
    else:
        if ingredient.density_g_per_ml is None:
            raise ValueError(
                f"Surovina {ingredient.name} nemá prepočet mililitrov na gramy."
            )
        grams = _multiply_exact(quantity.amount, ingredient.density_g_per_ml)
    return _multiply_exact(grams, ingredient.edible_ratio)


def _natural_join(values: Sequence[str]) -> str:
    if len(values) == 1:
        return values[0]
    if len(values) == 2:
        return " a ".join(values)
    return ", ".join(values[:-1]) + " a " + values[-1]


def _large_pan_batch_step(
    source_template: str,
    rendered_step: str,
    rendered: Sequence[RenderedIngredient],
) -> str:
    """Replace single-pan timing with capacity-safe guidance for large batches."""
    folded = _fold(rendered_step)
    if (
        "panvic" not in folded
        or _TIME.search(folded) is None
        or _DONENESS.search(folded) is None
    ):
        return rendered_step

    step_items = tuple(
        item
        for item in rendered
        if any(
            marker in source_template
            for marker in (
                f"{{{item.slot.key}.amount}}",
                f"{{{item.slot.key}.name}}",
            )
        )
    )
    step_grams = sum((_edible_grams(item) for item in step_items), Decimal("0"))
    if not step_items or step_grams <= _PAN_BATCH_LIMIT_GRAMS:
        return rendered_step

    heat = _DISPLAYED_HEAT.search(rendered_step)
    doneness = _DISPLAYED_DONENESS.search(rendered_step)
    if heat is None or doneness is None:
        raise ValueError(
            "Veľká panvicová dávka nemá podporovaný deterministický postup."
        )

    ingredients = _natural_join(
        tuple(
            _REFERENCE_NAMES[item.ingredient.id] for item in step_items
        )
    )
    guidance = (
        f"Rozdeľ {ingredients} na menšie dávky tak, aby panvica nebola "
        "preplnená a pevné kúsky boli rozložené v jednej vrstve. Priprav ich "
        "postupne v tej istej panvici."
    )
    doneness_text = doneness.group(0).rstrip(".!?")
    per_batch = (
        f"Každú dávku tepelne uprav v panvici {heat.group(0)}, "
        f"{doneness_text}."
    )
    return f"{guidance} {per_batch}"


def _large_vessel_batch_steps(
    instructions: tuple[str, ...],
    rendered: Sequence[RenderedIngredient],
) -> tuple[str, ...]:
    """Split only oven batches that genuinely need more baking surface."""
    total = sum((_edible_grams(item) for item in rendered), Decimal("0"))
    for item in rendered:
        if item.slot.water_ml_per_adult is None:
            continue
        adult_equivalents = item.quantity.amount / item.slot.amount_per_adult
        total += _multiply_exact(adult_equivalents, item.slot.water_ml_per_adult)
    if total <= _LARGE_VESSEL_BATCH_LIMIT:
        return instructions

    result = list(instructions)
    vessels = (
        ("pekac", "dva pekáče", "dva pekace"),
        ("plech", "dva plechy", "dva plechy"),
    )
    for vessel_root, vessel_text, existing_marker in vessels:
        folded = tuple(_fold(step) for step in result)
        if any(existing_marker in step for step in folded):
            continue
        target = next(
            (
                index
                for index, step in enumerate(folded)
                if vessel_root in step and _COOKING_ACTION.search(step) is not None
            ),
            None,
        )
        if target is None:
            continue
        result[target] = (
            f"Rozdeľ túto veľkú dávku medzi {vessel_text} a v každom zachovaj "
            f"rovnaký pomer surovín. {result[target]}"
        )
    return tuple(result)


def _pantry_names(candidate: RecipeCandidate) -> tuple[str, ...]:
    by_id = {ingredient.id: ingredient for ingredient in _catalog_ingredients()}
    names = []
    for ingredient_id in candidate.template.pantry_basics:
        if ingredient_id in PANTRY_BASIC_NAMES:
            names.append(PANTRY_BASIC_NAMES[ingredient_id])
            continue
        ingredient = by_id.get(ingredient_id)
        if ingredient is None:
            raise ValueError(f"Neznáma základná surovina: {ingredient_id}")
        names.append(ingredient.name)
    return tuple(names)


def _allowed_ingredient_forms(
    rendered: Sequence[RenderedIngredient], pantry_ids: Sequence[str]
) -> tuple[str, ...]:
    forms = {
        form
        for item in rendered
        for form in (*_ingredient_forms(item.ingredient), *item.ingredient.synonyms)
    }
    known = {ingredient.id: ingredient for ingredient in _catalog_ingredients()}
    for ingredient_id in pantry_ids:
        if ingredient_id in PANTRY_BASIC_NAMES:
            forms.update(_EXTRA_PANTRY_FORMS[ingredient_id])
            continue
        ingredient = known.get(ingredient_id)
        if ingredient is not None:
            forms.update((*_ingredient_forms(ingredient), *ingredient.synonyms))
    return tuple(sorted(forms))


def _validate_measured_ingredient_mentions(
    folded_steps: str,
    rendered: Sequence[RenderedIngredient],
    pantry_ids: Sequence[str],
) -> None:
    allowed_patterns = tuple(
        _phrase_pattern(form) for form in _allowed_ingredient_forms(rendered, pantry_ids)
    )
    references = sorted(
        (*_AMOUNT.finditer(folded_steps), *_PINCH_AMOUNT.finditer(folded_steps)),
        key=lambda match: match.start(),
    )
    for reference in references:
        remainder = folded_steps[reference.end() :].lstrip()
        if any(pattern.match(remainder) for pattern in allowed_patterns):
            continue
        mentioned = re.match(r"\w+", remainder)
        name = mentioned.group() if mentioned is not None else "uvedená po množstve"
        raise ValueError(
            f"Surovina {name} je v postupe, ale chýba v zozname surovín."
        )


def _controlled_follow_up_payload(value: str) -> str | None:
    words = value.split()
    for index, word in enumerate(words):
        if word not in _FOLDED_IMPERATIVES:
            continue
        prefix = " ".join(words[:index])
        if (
            not prefix
            or prefix == "potom"
            or _FOLLOW_UP_TARGET.fullmatch(prefix) is not None
        ):
            return " ".join(words[index + 1 :])
    return None


def _starts_controlled_follow_up(value: str) -> bool:
    return _controlled_follow_up_payload(value) is not None


def _marker_at(words: Sequence[str], index: int) -> tuple[str, int] | None:
    for marker in _ADDITION_DESTINATION_MARKERS:
        if tuple(words[index : index + len(marker)]) == marker:
            return " ".join(marker), len(marker)
    return None


def _parse_addition_clause(value: str) -> _AdditionClause:
    words = value.split()
    follow_up = None
    for index, word in enumerate(words):
        if word != "a":
            continue
        candidate = " ".join(words[index + 1 :])
        if _starts_controlled_follow_up(candidate):
            follow_up = candidate
            words = words[:index]
            break

    destination_marker = None
    destination = None
    for index in range(len(words)):
        match = _marker_at(words, index)
        if match is None:
            continue
        destination_marker, marker_length = match
        destination = " ".join(words[index + marker_length :])
        words = words[:index]
        break

    sources = tuple(
        part.strip()
        for part in " ".join(words).split(" a ")
        if part.strip()
    )
    return _AdditionClause(
        sources=sources,
        destination_marker=destination_marker,
        destination=destination,
        follow_up=follow_up,
    )


def _is_allowed_ingredient_phrase(
    value: str,
    allowed_patterns: Sequence[re.Pattern[str]],
    allowed_cuts: frozenset[str],
) -> bool:
    remainder = value.strip()
    amount = _AMOUNT.match(remainder) or _PINCH_AMOUNT.match(remainder)
    if amount is not None:
        remainder = remainder[amount.end() :].lstrip()
    for pattern in allowed_patterns:
        ingredient = pattern.match(remainder)
        if ingredient is None:
            continue
        suffix = remainder[ingredient.end() :].strip()
        if not suffix or suffix in allowed_cuts:
            return True
    return False


def _is_allowed_destination(
    marker: str,
    value: str,
    allowed_patterns: Sequence[re.Pattern[str]],
    allowed_cuts: frozenset[str],
) -> bool:
    if not value:
        return False
    if marker == "do" and _VESSEL.fullmatch(value) is not None:
        return True
    return all(
        _is_allowed_ingredient_phrase(part, allowed_patterns, allowed_cuts)
        for part in value.split(" a ")
    )


def _is_complete_follow_up_context(value: str) -> bool:
    remainder = value.strip()
    consumed = False
    while remainder:
        context = _FOLLOW_UP_ACTION_CONTEXT.match(remainder)
        if context is not None:
            remainder = remainder[context.end() :].lstrip()
            consumed = True
            continue

        has_time_prefix = remainder.startswith("za ")
        time_value = remainder[3:] if has_time_prefix else remainder
        time = _TIME.match(time_value)
        if time is None:
            return False
        consumed_length = time.end() + (3 if has_time_prefix else 0)
        remainder = remainder[consumed_length:].lstrip()
        consumed = True
    return consumed


def _validate_follow_up_payload(
    value: str,
    allowed_patterns: Sequence[re.Pattern[str]],
    allowed_cuts: frozenset[str],
) -> None:
    payload = _controlled_follow_up_payload(value)
    if payload is None:
        raise ValueError("Následný pokyn nemá podporovaný riadený tvar.")
    controlled_target = _FOLLOW_UP_TARGET.match(payload)
    target_context = None
    if controlled_target is not None and (
        controlled_target.end() == len(payload)
        or payload[controlled_target.end()].isspace()
    ):
        target_context = payload[controlled_target.end() :].lstrip()
    if (
        not payload
        or _is_complete_follow_up_context(payload)
        or (
            target_context is not None
            and (
                not target_context
                or _is_complete_follow_up_context(target_context)
            )
        )
        or _is_allowed_ingredient_phrase(payload, allowed_patterns, allowed_cuts)
    ):
        return
    raise ValueError(
        "Použitá surovina je v následnom pokyne, ale chýba v zozname surovín."
    )


def _validate_ingredient_introductions(
    folded_steps: str,
    rendered: Sequence[RenderedIngredient],
    pantry_ids: Sequence[str],
) -> None:
    allowed_patterns = tuple(
        _phrase_pattern(form) for form in _allowed_ingredient_forms(rendered, pantry_ids)
    )
    allowed_cuts = frozenset(
        _fold(item.slot.cut) for item in rendered if item.slot.cut is not None
    )
    for action in _INGREDIENT_INTRODUCTION.finditer(folded_steps):
        clause = re.split(
            r"(?<!\d),(?!\d)|[.;]", folded_steps[action.end() :], maxsplit=1
        )[0]
        parsed = _parse_addition_clause(clause)
        if not parsed.sources or not all(
            _is_allowed_ingredient_phrase(source, allowed_patterns, allowed_cuts)
            for source in parsed.sources
        ):
            raise ValueError(
                "Použitá surovina je v postupe, ale chýba v zozname surovín."
            )
        if parsed.destination_marker is not None and not _is_allowed_destination(
            parsed.destination_marker,
            parsed.destination or "",
            allowed_patterns,
            allowed_cuts,
        ):
            raise ValueError(
                "Cieľ pridania musí byť nádoba alebo surovina zo zoznamu."
            )
        if parsed.follow_up is not None:
            _validate_follow_up_payload(
                parsed.follow_up,
                allowed_patterns,
                allowed_cuts,
            )

    for action in _INGREDIENT_TARGET_START.finditer(folded_steps):
        clause = re.split(
            r"(?<!\d),(?!\d)|[.;]", folded_steps[action.end() :], maxsplit=1
        )[0]
        if not any(pattern.search(clause) for pattern in allowed_patterns):
            raise ValueError(
                "Použitá surovina je v postupe, ale chýba v zozname surovín."
            )


def _validate_step_detail(step: str) -> None:
    folded = _fold(step)
    first = re.match(r"\w+", step, re.UNICODE)
    if first is None or _fold(first.group()) not in _FOLDED_IMPERATIVES:
        raise ValueError("Každý krok musí začínať slovesom v rozkazovacom spôsobe.")

    concise = re.sub(r"[^\w\s]", "", folded).strip()
    if concise in _FOLDED_GENERIC_STEPS:
        raise ValueError("Samostatný pokyn je príliš všeobecný na varenie.")

    if _COOKING_ACTION.search(folded) is None:
        return
    if folded.startswith("predhrej"):
        if _HEAT.search(folded) is None:
            raise ValueError("Predhriatie musí uvádzať teplotu.")
        return
    if _VESSEL.search(folded) is None:
        raise ValueError("Tepelný krok musí uvádzať nádobu alebo pomôcku.")
    if _HEAT.search(folded) is None:
        raise ValueError("Tepelný krok musí uvádzať intenzitu ohrevu alebo teplotu.")
    capacity_safe_batch = all(
        marker in folded
        for marker in (
            "kazdu davku",
            "jednej vrstve",
            "postupne v tej istej panvici",
        )
    )
    if _TIME.search(folded) is None and not capacity_safe_batch:
        raise ValueError("Tepelný krok musí uvádzať čas prípravy v minútach.")
    if _DONENESS.search(folded) is None:
        raise ValueError("Tepelný krok musí uvádzať viditeľný výsledok hotovosti.")


def _validate_ingredient_mentions(
    instructions: Sequence[str],
    rendered: Sequence[RenderedIngredient],
    pantry_ids: Sequence[str],
) -> None:
    folded_steps = _fold(" ".join(instructions))
    selected_ids = {item.ingredient.id for item in rendered}
    allowed_ids = selected_ids | set(pantry_ids)

    for item in rendered:
        if not any(
            _phrase_pattern(form).search(folded_steps)
            for form in _ingredient_forms(item.ingredient)
        ):
            raise ValueError(
                f"Surovina {item.ingredient.name} zo zoznamu chýba v postupe."
            )

    known = {ingredient.id: ingredient for ingredient in _catalog_ingredients()}
    for ingredient_id, ingredient in known.items():
        if ingredient_id in allowed_ids:
            continue
        terms = {
            ingredient.name,
            *ingredient.synonyms,
            _QUANTITY_NAMES.get(ingredient_id, ingredient.name),
            *_EXTRA_INGREDIENT_FORMS.get(ingredient_id, ()),
        }
        family = product_family(ingredient_id)
        if family is not None and not family.isdisjoint(allowed_ids):
            shared_forms = {
                _fold(form) for form in product_family_shared_forms(ingredient_id)
            }
            terms = {term for term in terms if _fold(term) not in shared_forms}
        if any(_phrase_pattern(term).search(folded_steps) for term in terms):
            raise ValueError(
                f"Surovina {ingredient.name} je v postupe, ale chýba v zozname surovín."
            )
    _validate_measured_ingredient_mentions(folded_steps, rendered, pantry_ids)
    _validate_ingredient_introductions(folded_steps, rendered, pantry_ids)


def _validate_rendered_language(
    name: str,
    instructions: Sequence[str],
    rendered: Sequence[RenderedIngredient],
    pantry_ids: Sequence[str],
) -> None:
    if len(instructions) < 3:
        raise ValueError("Recept musí mať aspoň tri konkrétne kroky.")
    if any("{" in step or "}" in step for step in instructions):
        raise ValueError("Recept obsahuje nevyriešený placeholder.")

    folded = _fold(f"{name} {' '.join(instructions)}")
    if re.search(r"\bstehennych\s+rezikov\b", folded):
        raise ValueError("Recept obsahuje nesprávnu slovenčinu: stehenných rezíkov.")

    for step in instructions:
        _validate_step_detail(step)
    _validate_ingredient_mentions(instructions, rendered, pantry_ids)

    # Existing high-confidence checks remain the final release gate. They do
    # not create or rewrite recipe text.
    validate_recipe_language(name, list(instructions))


@lru_cache(maxsize=4096)
def _validate_rendered_language_cached(
    name: str,
    instructions: tuple[str, ...],
    rendered: tuple[RenderedIngredient, ...],
    pantry_ids: tuple[str, ...],
) -> None:
    _validate_rendered_language(name, instructions, rendered, pantry_ids)


def render_meal(
    candidate: RecipeCandidate,
    *,
    adults: int,
    children: int,
    covered_days: int,
) -> RenderedMeal:
    """Render one ranked candidate without rounding its structured values."""
    if not isinstance(candidate, RecipeCandidate):
        raise TypeError("candidate must be a RecipeCandidate")
    _validate_inputs(adults, children, covered_days)
    storage_rule = candidate.template.storage
    if (
        candidate.template.version >= 2
        and storage_rule is not None
        and covered_days > storage_rule.refrigerated_days
    ):
        raise ValueError("Plán presahuje bezpečnú dobu uchovania v chladničke.")
    selections = _validated_selections(candidate)
    rendered = tuple(
        _render_ingredient(
            selection,
            adults=adults,
            children=children,
            covered_days=covered_days,
        )
        for selection in selections
    )
    portions = (adults + children) * covered_days
    nutrition = estimate_recipe_nutrition(
        [(item.ingredient, _edible_grams(item)) for item in rendered],
        adult_servings=Decimal(portions),
    )

    title_slots = {
        item.slot.key: _SlotWording(
            ingredient_id=item.ingredient.id,
            name=item.ingredient.name,
            reference_name=item.ingredient.name,
            amount=item.display_amount,
            cut=item.slot.cut or "",
            water=_water_amount(item),
        )
        for item in rendered
    }
    instruction_slots = {
        item.slot.key: _SlotWording(
            ingredient_id=item.ingredient.id,
            name=_quantity_name(item),
            reference_name=_reference_name(item),
            amount=item.display_amount,
            cut=item.slot.cut or "",
            water=_water_amount(item),
        )
        for item in rendered
    }
    name = _render_template(
        candidate.template.name_template,
        title_slots,
        portions,
        label="názve receptu",
        prepositional_names=True,
    )
    name = name[:1].upper() + name[1:]
    instructions = tuple(
        _large_pan_batch_step(
            instruction.text,
            _render_template(
                instruction.text,
                instruction_slots,
                portions,
                label="kroku receptu",
                omit_amounts=True,
            ),
            rendered,
        )
        for instruction in candidate.template.instructions
    )
    instructions = _large_vessel_batch_steps(instructions, rendered)
    pantry_ids = tuple(candidate.template.pantry_basics)
    try:
        _validate_rendered_language_cached(name, instructions, rendered, pantry_ids)
    except TypeError:
        # Keep accepting callers that construct Sequence fields with lists.
        _validate_rendered_language(name, instructions, rendered, pantry_ids)

    return RenderedMeal(
        template_id=candidate.template.id,
        candidate_key=candidate.key,
        name=name,
        portions=portions,
        covered_days=covered_days,
        ingredients=rendered,
        pantry_basics=_pantry_names(candidate),
        instructions=instructions,
        nutrition=nutrition,
        storage=(
            storage_rule.instruction
            if candidate.template.version >= 2
            and storage_rule is not None
            and covered_days > 1
            else None
        ),
    )


def _money_text(value: Decimal) -> str:
    return format(value, ".2f").replace(".", ",")


def _quantity_text(quantity: Quantity) -> str:
    unit = "ks" if quantity.unit == "piece" else quantity.unit
    return f"{_decimal_text(quantity.amount)} {unit}"


def build_shopping_list(
    rendered_meals: Sequence[RenderedMeal], pantry: Sequence[PantryEntry]
) -> list[dict]:
    """Build store-grouped purchases from exact rendered quantities."""
    unknown_pantry = {
        entry.ingredient_id for entry in pantry if entry.quantity is None
    }
    purchases: dict[tuple[object, ...], tuple[RenderedIngredient, Quantity]] = {}
    regular_purchases: dict[str, tuple[RenderedIngredient, Quantity]] = {}
    pantry_requirements: dict[str, Decimal] = {}
    purchase_keys_by_store: dict[str, list[tuple[object, ...]]] = {}
    ingredients: dict[str, Ingredient] = {}
    for meal in rendered_meals:
        for rendered in meal.ingredients:
            offer = rendered.offer
            ingredients[rendered.ingredient.id] = rendered.ingredient
            required_grams = _quantity_in_unit(
                rendered.quantity, "g", rendered.ingredient
            )
            if required_grams is None:
                raise ValueError(
                    "Receptová dávka nemá jednotku kompatibilnú so surovinou."
                )
            if rendered.selection.source == "pantry":
                pantry_requirements[rendered.ingredient.id] = _add_exact(
                    pantry_requirements.get(
                        rendered.ingredient.id, Decimal("0")
                    ),
                    required_grams.amount,
                )
                continue
            if offer is None:
                current = regular_purchases.get(rendered.ingredient.id)
                if current is None:
                    regular_purchases[rendered.ingredient.id] = (
                        rendered,
                        required_grams,
                    )
                else:
                    regular_purchases[rendered.ingredient.id] = (
                        current[0],
                        Quantity(
                            _add_exact(current[1].amount, required_grams.amount),
                            "g",
                        ),
                    )
                continue
            key = (
                offer.offer_key,
                offer.package,
                offer.pricing_basis,
                rendered.ingredient.id,
            )
            current = purchases.get(key)
            if current is None:
                purchases[key] = (rendered, required_grams)
                purchase_keys_by_store.setdefault(offer.store, []).append(key)
                continue
            purchases[key] = (
                current[0],
                Quantity(
                    _add_exact(current[1].amount, required_grams.amount),
                    "g",
                ),
            )

    pantry_balances: dict[str, Decimal] = {}
    for entry in pantry:
        ingredient = ingredients.get(entry.ingredient_id)
        if ingredient is None or entry.quantity is None:
            continue
        converted = _quantity_in_unit(entry.quantity, "g", ingredient)
        if converted is None:
            continue
        pantry_balances[entry.ingredient_id] = _add_exact(
            pantry_balances.get(entry.ingredient_id, Decimal("0")),
            converted.amount,
        )
    for ingredient_id, required_amount in pantry_requirements.items():
        pantry_balances[ingredient_id] = max(
            Decimal("0"),
            _add_exact(
                pantry_balances.get(ingredient_id, Decimal("0")),
                -required_amount,
            ),
        )

    groups: dict[str, list[dict]] = {}
    for keys in purchase_keys_by_store.values():
        for key in keys:
            rendered, required_grams = purchases[key]
            offer = rendered.offer
            ingredient_id = rendered.ingredient.id
            available_grams = Quantity(
                pantry_balances.get(ingredient_id, Decimal("0")), "g"
            )
            package_grams = _quantity_in_unit(
                offer.package.content, "g", rendered.ingredient
            )
            if package_grams is None:
                raise ValueError(
                    "Balenie ponuky nemá jednotku kompatibilnú s receptovou dávkou."
                )
            if offer.pricing_basis == "weight":
                used_amount = min(required_grams.amount, available_grams.amount)
                missing_amount = _add_exact(required_grams.amount, -used_amount)
                bought_amount = max(Decimal("0"), missing_amount)
                packages = 0 if bought_amount == 0 else 1
                leftover_grams = Quantity(Decimal("0"), "g")
            else:
                requirement = purchase_requirement(
                    required_grams,
                    available_grams,
                    PackageSize(package_grams),
                )
                used_amount = requirement.used_from_pantry.amount
                bought_amount = requirement.to_buy.amount
                packages = requirement.packages
                leftover_grams = requirement.leftover
            pantry_balances[ingredient_id] = _add_exact(
                pantry_balances.get(ingredient_id, Decimal("0")),
                -used_amount,
            )
            display_required = _quantity_in_unit(
                required_grams,
                rendered.quantity.unit,
                rendered.ingredient,
            )
            display_leftover = _quantity_in_unit(
                leftover_grams,
                rendered.quantity.unit,
                rendered.ingredient,
            )
            display_to_buy = _quantity_in_unit(
                Quantity(bought_amount, "g"),
                rendered.quantity.unit,
                rendered.ingredient,
            )
            if (
                display_required is None
                or display_leftover is None
                or display_to_buy is None
            ):
                raise ValueError(
                    "Výsledok nákupu nemá jednotku kompatibilnú s receptovou dávkou."
                )
            price_multiplier = (
                bought_amount / package_grams.amount
                if offer.pricing_basis == "weight"
                else Decimal(packages)
            )
            total_price = _multiply_exact(offer.sale_price, price_multiplier)
            original_price = (
                None
                if offer.original_price is None
                else _multiply_exact(offer.original_price, price_multiplier)
            )
            row = {
                    "offer_key": offer.offer_key,
                    "nazov": offer.product_name,
                    "obchod": offer.store,
                    "jednotka": _display_amount(offer.package.content),
                    "mnozstvo": packages,
                    "cena": _money_text(total_price),
                    "povodna": (
                        None
                        if original_price is None
                        else _money_text(original_price)
                    ),
                    "potrebne": _decimal_text(display_required.amount),
                    "potrebna_jednotka": (
                        "ks"
                        if display_required.unit == "piece"
                        else display_required.unit
                    ),
                    "cena_za_balenie": _money_text(offer.sale_price),
                    "povodna_za_balenie": (
                        None
                        if offer.original_price is None
                        else _money_text(offer.original_price)
                    ),
                    "zostava": _quantity_text(display_leftover),
                    "source_url": offer.source_url,
                    **(
                        {"mnozstvo_nezname": True}
                        if rendered.ingredient.id in unknown_pantry
                        else {}
                    ),
                }
            if offer.pricing_basis == "weight":
                row.update({
                    "predaj_na_vahu": True,
                    # Canonical ratio of the bought weight to the leaflet's
                    # priced unit. Receipt verification must never infer this
                    # value back from monetary totals.
                    "weight_multiplier": format(price_multiplier.normalize(), "f"),
                    "kupit": _decimal_text(display_to_buy.amount),
                })
            if offer.loyalty_price is not None:
                loyalty_total = _multiply_exact(offer.loyalty_price, price_multiplier)
                row.update({
                    "cena_s_kartou": _money_text(loyalty_total),
                    "cena_s_kartou_za_balenie": _money_text(offer.loyalty_price),
                    "zlava_s_kartou": offer.loyalty_discount or "",
                    "vernostny_program": offer.loyalty_program,
                    "minimalny_nakup": (
                        None
                        if offer.loyalty_minimum_basket is None
                        else _decimal_text(offer.loyalty_minimum_basket).replace(".", ",")
                    ),
                    "podmienka_s_kartou": offer.loyalty_condition,
                })
            groups.setdefault(offer.store, []).append(row)
    regular_rows = []
    for ingredient_id in sorted(regular_purchases):
        rendered, required_grams = regular_purchases[ingredient_id]
        ingredient = rendered.ingredient
        available_grams = Quantity(
            pantry_balances.get(ingredient_id, Decimal("0")), "g"
        )
        used_amount = min(required_grams.amount, available_grams.amount)
        missing_amount = max(
            Decimal("0"), _add_exact(required_grams.amount, -used_amount)
        )
        pantry_balances[ingredient_id] = _add_exact(
            pantry_balances.get(ingredient_id, Decimal("0")), -used_amount
        )
        rule = regular_purchase_rule(ingredient, rendered.quantity.unit)
        package_grams = _quantity_in_unit(rule.package, "g", ingredient)
        if package_grams is None or package_grams.amount <= 0:
            raise ValueError(
                "Bežné balenie nemá jednotku kompatibilnú s receptovou dávkou."
            )
        if rule.pricing_basis == "weight":
            bought_amount = missing_amount
            packages = 0 if bought_amount == 0 else 1
            leftover_grams = Quantity(Decimal("0"), "g")
        else:
            requirement = purchase_requirement(
                Quantity(missing_amount, "g"),
                Quantity(Decimal("0"), "g"),
                PackageSize(package_grams),
            )
            bought_amount = requirement.to_buy.amount
            packages = requirement.packages
            leftover_grams = requirement.leftover
        display_required = _quantity_in_unit(
            required_grams, rendered.quantity.unit, ingredient
        )
        display_leftover = _quantity_in_unit(
            leftover_grams, rendered.quantity.unit, ingredient
        )
        display_to_buy = _quantity_in_unit(
            Quantity(bought_amount, "g"), rendered.quantity.unit, ingredient
        )
        if (
            display_required is None
            or display_leftover is None
            or display_to_buy is None
        ):
            raise ValueError(
                "Bežný nákup nemá jednotku kompatibilnú s receptovou dávkou."
            )
        row = {
            "offer_key": f"regular:{ingredient_id}",
            "ingredient_id": ingredient_id,
            "nazov": ingredient.name,
            "obchod": "Dokúpiť bežne",
            "jednotka": _display_amount(rule.package),
            "mnozstvo": packages,
            "cena": None,
            "povodna": None,
            "potrebne": _decimal_text(display_required.amount),
            "potrebna_jednotka": (
                "ks" if display_required.unit == "piece" else display_required.unit
            ),
            "cena_za_balenie": None,
            "povodna_za_balenie": None,
            "zostava": _quantity_text(display_leftover),
            "source_url": None,
            "bez_akcie": True,
            "cena_neznama": True,
            **(
                {"mnozstvo_nezname": True}
                if ingredient_id in unknown_pantry
                else {}
            ),
        }
        if rule.pricing_basis == "weight":
            row.update(
                {
                    "predaj_na_vahu": True,
                    "kupit": _decimal_text(display_to_buy.amount),
                }
            )
        regular_rows.append(row)
    if regular_rows:
        groups["Dokúpiť bežne"] = regular_rows
    return [
        {"obchod": store, "polozky": items}
        for store, items in groups.items()
    ]
