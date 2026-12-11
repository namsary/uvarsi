"""Canonical ingredients and nutrition values used by the recipe engine."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, DecimalException
from enum import Enum
import json
from pathlib import Path
from types import MappingProxyType
from typing import Iterable, Sequence
import unicodedata


DEFAULT_CATALOG_PATH = Path(__file__).with_name("catalog") / "ingredients.json"
SUPPORTED_CATALOG_VERSION = 1
SUPPORTED_NUTRITION_BASIS = "per 100 g edible portion"
ALLOWED_ROLES = frozenset(
    {
        "protein",
        "starch",
        "vegetable",
        "fruit",
        "aromatic",
        "fat",
        "seasoning",
        "dairy",
    }
)
CATALOG_KEYS = frozenset({"catalog_version", "nutrition_basis", "ingredients"})
INGREDIENT_KEYS = frozenset(
    {
        "id",
        "name",
        "synonyms",
        "category",
        "roles",
        "diet_tags",
        "allergens",
        "edible_ratio",
        "grams_per_piece",
        "density_g_per_ml",
        "nutrition",
    }
)
NUTRITION_KEYS = frozenset(
    {"kcal", "protein_g", "fat_g", "carbs_g", "source", "verified_on"}
)
PRODUCT_FAMILIES = (
    frozenset(("chickpeas", "chickpeas_canned")),
    frozenset(("beans", "beans_canned")),
    frozenset(("chicken_thigh", "chicken_thigh_meat")),
    frozenset(("lentils", "red_lentils")),
    frozenset(("sauerkraut", "white_cabbage")),
    frozenset(("mackerel", "smoked_mackerel")),
)
PRODUCT_FAMILY_SHARED_FORMS = MappingProxyType(
    {
        PRODUCT_FAMILIES[0]: frozenset(("cícer", "cíceru")),
        PRODUCT_FAMILIES[1]: frozenset(
            (
                "fazuľa",
                "červená fazuľa",
                "červené fazule",
                "červenej fazule",
                "červenú fazuľu",
            )
        ),
        PRODUCT_FAMILIES[2]: frozenset(
            ("kuracie stehno", "kuracie stehná", "kuracích stehien")
        ),
        PRODUCT_FAMILIES[3]: frozenset(
            ("šošovica", "šošovice", "šošovicu", "šošovicou")
        ),
        PRODUCT_FAMILIES[4]: frozenset(("kapusta", "kapusty", "kapustu")),
        PRODUCT_FAMILIES[5]: frozenset(
            ("makrela", "makrely", "makrelu", "makrelou")
        ),
    }
)
PRODUCT_FAMILY_AMBIGUOUS_OFFER_FORMS = MappingProxyType(
    {
        PRODUCT_FAMILIES[0]: PRODUCT_FAMILY_SHARED_FORMS[PRODUCT_FAMILIES[0]],
        PRODUCT_FAMILIES[1]: PRODUCT_FAMILY_SHARED_FORMS[PRODUCT_FAMILIES[1]],
        PRODUCT_FAMILIES[3]: PRODUCT_FAMILY_SHARED_FORMS[PRODUCT_FAMILIES[3]],
        PRODUCT_FAMILIES[4]: PRODUCT_FAMILY_SHARED_FORMS[PRODUCT_FAMILIES[4]],
    }
)
INGREDIENT_AMBIGUOUS_OFFER_FORMS = MappingProxyType(
    {
        "apple_cider_vinegar": frozenset(("ocot",)),
        "bacon": frozenset(("slanina",)),
        "beef_chuck": frozenset(
            ("hovädzie na guláš", "hovädzie mäso na guláš", "hovädzie kocky")
        ),
        "ham": frozenset(("šunka", "krájaná šunka")),
        "pork_loin": frozenset(("bravčové karé",)),
        "smoked_sausage": frozenset(("klobása",)),
        "wheat_flour": frozenset(("pšeničná múka", "múka")),
        # Plain „biela fazuľa“ in a flyer is usually the dry pulse; only a
        # label that says canned, sterilized or in brine is the drained can.
        "white_beans_canned": frozenset(("biela fazuľa",)),
    }
)
INGREDIENT_FORBIDDEN_OFFER_QUALIFIERS = MappingProxyType(
    {
        # Sladký/ochutený cottage nepatrí do slaného jedla (alfa test A13).
        "cottage_cheese": frozenset(
            (
                ("sladká",),
                ("sladka",),
                ("sladký",),
                ("sladky",),
                ("ochutený",),
                ("ochuteny",),
                ("s",),
                ("so",),
            )
        ),
        # Fritovací olej sa predáva v 3–5 l baleniach na fritovanie; do
        # receptu s pár lyžicami oleja by pridal 10 € (alfa test A13).
        "oil": frozenset(
            (
                ("fritovací",),
                ("fritovaci",),
                ("fritovanie",),
            )
        ),
        # Eidam and Gouda are grated hard cheese only as a plain block or
        # counter piece; breaded, processed, sliced or flavoured products
        # are different foods in a recipe.
        "hard_cheese": frozenset(
            (
                ("obaľovaný",),
                ("obalovany",),
                ("tavený",),
                ("taveny",),
                ("plátky",),
                ("platky",),
                ("údený",),
                ("udeny",),
                ("s",),
                ("so",),
            )
        ),
        "pasta": frozenset(
            (
                ("instantné",),
                ("instantne",),
                ("instantná",),
                ("instantna",),
                ("instantných",),
                ("instantnych",),
            )
        ),
        "apple_cider_vinegar": frozenset(
            (("vínny",), ("vinny",), ("liehový",), ("liehovy",))
        ),
        "bacon": frozenset(
            (
                ("s",),
                ("so",),
                ("varená",),
                ("varena",),
                ("kuracia",),
                ("kurací",),
                ("kuraci",),
                ("morčacia",),
                ("morčací",),
                ("morcacia",),
                ("morcaci",),
                ("chipsy",),
            )
        ),
        # Only the plain yeast side dumpling; filled, fruit, potato and
        # dry-mix products are different foods.
        "bread_dumpling": frozenset(
            (
                ("s",),
                ("so",),
                ("plnená",),
                ("plnena",),
                ("ovocná",),
                ("ovocna",),
                ("slivková",),
                ("slivkova",),
                ("jahodová",),
                ("jahodova",),
                ("marhuľová",),
                ("marhulova",),
                ("čučoriedková",),
                ("cucoriedkova",),
                ("tvarohová",),
                ("tvarohova",),
                ("zemiaková",),
                ("zemiakova",),
                ("bramborová",),
                ("bramborova",),
                ("sladká",),
                ("sladka",),
                ("mrazená",),
                ("mrazena",),
                ("zmes",),
                ("na",),
            )
        ),
        "cauliflower": frozenset((("ružičky",), ("ruzicky",))),
        "chives": frozenset(
            (
                ("s",),
                ("so",),
                ("sušená",),
                ("susena",),
                ("syr",),
                ("syrová",),
                ("syrova",),
                ("nátierka",),
                ("natierka",),
                ("maslo",),
                ("tvaroh",),
                ("žervé",),
                ("zerve",),
                ("dresing",),
            )
        ),
        "ham": frozenset(
            (
                ("kuracia",),
                ("kuracie",),
                ("kurací",),
                ("kuraci",),
                ("morčacia",),
                ("morčacie",),
                ("morčací",),
                ("morcacia",),
                ("morcacie",),
                ("morcaci",),
            )
        ),
        "lentils": frozenset(
            (("červená",), ("cervena",), ("ružová",), ("ruzova",))
        ),
        "pork_loin": frozenset((("s", "kosťou"), ("s", "kostou"))),
        "pork_shoulder": frozenset((("s", "kosťou"), ("s", "kostou"))),
        "smoked_sausage": frozenset(
            (
                ("s",),
                ("so",),
                ("chilli",),
                ("čili",),
                ("cili",),
                ("syr",),
                ("syrom",),
                ("syrová",),
                ("syrova",),
                ("syrový",),
                ("syrovy",),
            )
        ),
        "wheat_flour": frozenset(
            (("polohrubá",), ("polohruba",), ("hrubá",), ("hruba",))
        ),
        "white_cabbage": frozenset(
            (
                ("červená",),
                ("cervena",),
                ("kvasená",),
                ("kvasena",),
                ("kyslá",),
                ("kysla",),
            )
        ),
        # Plain dry breadcrumbs only; gluten-free, corn or seasoned crumbs
        # behave and taste differently in a classic breading.
        "breadcrumbs": frozenset(
            (
                ("bezlepková",),
                ("bezlepkova",),
                ("kukuričná",),
                ("kukuricna",),
                ("ochutená",),
                ("ochutena",),
                ("korenená",),
                ("korenena",),
                ("s",),
                ("so",),
            )
        ),
        # A plain roasting chicken, not a ready-cooked or marinated one.
        "chicken_whole": frozenset(
            (
                ("grilované",),
                ("grilovane",),
                ("pečené",),
                ("pecene",),
                ("údené",),
                ("udene",),
                ("marinované",),
                ("marinovane",),
                ("bbq",),
            )
        ),
        "beef_round": frozenset(
            (
                ("s", "kosťou"),
                ("s", "kostou"),
                ("mleté",),
                ("mlete",),
                ("údené",),
                ("udene",),
                ("sušené",),
                ("susene",),
            )
        ),
        # Root celery only; stalk celery and leaves are a different vegetable.
        "celeriac": frozenset(
            (
                ("stopkový",),
                ("stopkovy",),
                ("vňať",),
                ("vnat",),
                ("listový",),
                ("listovy",),
            )
        ),
        "mayonnaise": frozenset(
            (
                ("light",),
                ("ľahká",),
                ("lahka",),
                ("vegánska",),
                ("veganska",),
                ("s",),
                ("so",),
            )
        ),
        "mustard": frozenset(
            (
                ("s",),
                ("so",),
                ("sladká",),
                ("sladka",),
                ("medová",),
                ("medova",),
            )
        ),
        "pickled_cucumber": frozenset(
            (
                ("s",),
                ("so",),
                ("pálivé",),
                ("palive",),
            )
        ),
        # Ground blue poppy for a filling or topping; sugared or ready
        # fillings are a different product.
        "poppy_seed": frozenset(
            (
                ("s",),
                ("so",),
                ("náplň",),
                ("naplň",),
                ("napln",),
            )
        ),
        "tartar_sauce": frozenset((("light",), ("s",), ("so",))),
        "tomato_paste": frozenset(
            (("s",), ("so",), ("ochutený",), ("ochuteny",))
        ),
        # Red kidney beans only; white beans are a separate ingredient.
        "beans": frozenset((("biela",), ("biele",), ("bielej",))),
        "beans_canned": frozenset((("biela",), ("biele",), ("bielej",))),
        # Raw chicken liver only, not a mixed offal tray or a pâté.
        "chicken_liver": frozenset(
            (
                ("srdiečka",),
                ("srdiecka",),
                ("žalúdky",),
                ("zaludky",),
                ("paštéta",),
                ("pasteta",),
            )
        ),
        # Plain pork frankfurters; poultry, cheese-filled, spicy or meatless
        # sausages cook and taste differently in a frankfurter soup.
        "frankfurters": frozenset(
            (
                ("kuracie",),
                ("morčacie",),
                ("morcacie",),
                ("hydinové",),
                ("hydinove",),
                ("syrové",),
                ("syrove",),
                ("spišské",),
                ("spisske",),
                ("pikantné",),
                ("pikantne",),
                ("vegetariánske",),
                ("vegetarianske",),
                ("rastlinné",),
                ("rastlinne",),
                ("s",),
                ("so",),
            )
        ),
        # Green pods only; mixed vegetables or seasoned side dishes are
        # different products.
        "green_beans": frozenset(
            (("s",), ("so",), ("zmes",), ("žltá",), ("zlta",))
        ),
        # Savoy cabbage only; Brussels sprouts and curly kale are different
        # vegetables that share the word „kel“.
        "savoy_cabbage": frozenset(
            (
                ("ružičkový",),
                ("ruzickovy",),
                ("kučeravý",),
                ("kuceravy",),
                ("kaderavý",),
                ("kaderavy",),
            )
        ),
        # Smoked pork meat for cooking, not poultry or ready sliced ham.
        "smoked_pork": frozenset(
            (
                ("kuracie",),
                ("morčacie",),
                ("morcacie",),
                ("s", "kosťou"),
                ("s", "kostou"),
                ("koleno",),
                ("rebierka",),
            )
        ),
        # A whole raw fish for baking; smoked, marinated, canned or filleted
        # products have a different edible share or are already cooked.
        "trout": frozenset(
            (
                ("údený",),
                ("udeny",),
                ("údené",),
                ("udene",),
                ("filety",),
                ("filet",),
                ("filé",),
                ("file",),
                ("marinovaný",),
                ("marinovany",),
                ("pečený",),
                ("peceny",),
                ("v",),
            )
        ),
        "mackerel": frozenset(
            (
                ("údená",),
                ("udena",),
                ("údené",),
                ("udene",),
                ("filety",),
                ("filet",),
                ("filé",),
                ("file",),
                ("marinovaná",),
                ("marinovana",),
                ("pečená",),
                ("pecena",),
                ("v",),
            )
        ),
        "burger_bun": frozenset(
            (("bezlepkové",), ("bezlepkove",), ("bezlepková",), ("bezlepkova",))
        ),
        # A plain block or grated parmesan; flavoured or mixed products differ.
        "parmesan": frozenset((("s",), ("so",))),
        # Plain sour cream only, not a flavoured dip.
        "sour_cream": frozenset(
            (("s",), ("so",), ("dip",), ("ochutená",), ("ochutena",))
        ),
        # Soft flatbread for filling or a quick pizza, not baked crisps.
        "pita": frozenset((("chips",), ("chipsy",), ("lupienky",))),
        "burger_bun": frozenset(
            (("bezlepkové",), ("bezlepkove",), ("bezlepková",), ("bezlepkova",))
        ),
        # Canned whole kernels; popcorn kernels and cooked cobs are
        # different products.
        "sweet_corn": frozenset(
            (
                ("pukance",),
                ("klas",),
                ("klasy",),
                ("klasoch",),
                ("mrazená",),
                ("mrazena",),
                ("varená",),
                ("varena",),
            )
        ),
        # Plain dry rice noodles; instant cups and seasoned soup packs are
        # different products.
        "rice_noodles": frozenset(
            (
                ("instantné",),
                ("instantne",),
                ("instantná",),
                ("instantna",),
                ("polievka",),
                ("príchuťou",),
                ("prichutou",),
                ("s",),
                ("so",),
            )
        ),
        # Plain pitted olives in brine; stuffed, flavoured or oil-packed
        # olives and olive pastes are different products.
        "olives": frozenset(
            (
                ("plnené",),
                ("plnene",),
                ("s",),
                ("so",),
                ("oleji",),
                ("pasta",),
                ("tapenáda",),
                ("tapenada",),
            )
        ),
        # A whole hot-smoked mackerel; fillets have no bones to discount and
        # canned, marinated or spread products are different foods.
        "smoked_mackerel": frozenset(
            (
                ("filety",),
                ("filet",),
                ("filé",),
                ("file",),
                ("v",),
                ("s",),
                ("so",),
                ("natierka",),
                ("pomazánka",),
                ("pomazanka",),
                ("šalát",),
                ("salat",),
                ("marinovaná",),
                ("marinovana",),
            )
        ),
        # A raw bone-in turkey thigh for roasting; boneless, smoked, cooked
        # or cut products have a different yield or are already prepared.
        "turkey_thigh": frozenset(
            (
                ("bez", "kosti"),
                ("vykostené",),
                ("vykostene",),
                ("údené",),
                ("udene",),
                ("pečené",),
                ("pecene",),
                ("grilované",),
                ("grilovane",),
                ("marinované",),
                ("marinovane",),
                ("mleté",),
                ("mlete",),
                ("plátky",),
                ("platky",),
                ("kocky",),
                ("spodné",),
                ("spodne",),
                ("dolné",),
                ("dolne",),
            )
        ),
        # Wave 2, batch 5: Slovak classics.
        # Raw chicken liver only, not a mixed offal tray or a pâté.
        "chicken_liver": frozenset(
            (
                ("srdiečka",),
                ("srdiecka",),
                ("žalúdky",),
                ("zaludky",),
                ("paštéta",),
                ("pasteta",),
            )
        ),
        # Smoked pork meat for cooking, not poultry or ready sliced ham.
        # Raw fresh ribs; smoked, marinated or ready-roasted ribs are
        # different products.
        "pork_ribs": frozenset(
            (
                ("údené",),
                ("udene",),
                ("marinované",),
                ("marinovane",),
                ("pečené",),
                ("pecene",),
                ("grilované",),
                ("grilovane",),
                ("v",),
                ("s",),
                ("so",),
            )
        ),
        # Raw drumsticks; breaded, marinated or cooked products differ.
        "chicken_drumstick": frozenset(
            (
                ("obaľované",),
                ("obalovane",),
                ("marinované",),
                ("marinovane",),
                ("pečené",),
                ("pecene",),
                ("grilované",),
                ("grilovane",),
                ("údené",),
                ("udene",),
                ("v",),
                ("s",),
                ("so",),
            )
        ),
        # Raw duck legs for roasting; confit or ready-roasted legs are
        # already cooked.
        "duck_leg": frozenset(
            (
                ("konfitované",),
                ("konfitovane",),
                ("pečené",),
                ("pecene",),
                ("údené",),
                ("udene",),
                ("v",),
                ("s",),
                ("so",),
            )
        ),
        # Plain quark only, not a sweet dessert, spread or flavoured cream.
        "quark": frozenset(
            (
                ("dezert",),
                ("krém",),
                ("krem",),
                ("nátierka",),
                ("natierka",),
                ("ochutený",),
                ("ochuteny",),
                ("vanilkový",),
                ("vanilkovy",),
                ("s",),
                ("so",),
            )
        ),
        # Wave 2, batch 8: a fresh raw eggplant; grilled, pickled or
        # oil-packed eggplant and spreads are prepared foods.
        "eggplant": frozenset(
            (
                ("grilovaný",),
                ("grilovany",),
                ("pečený",),
                ("peceny",),
                ("nakladaný",),
                ("nakladany",),
                ("v",),
                ("oleji",),
                ("nátierka",),
                ("natierka",),
                ("pasta",),
                ("plátky",),
                ("platky",),
            )
        ),
        # Wave 2, batch 8: plain hulled buckwheat groats for cooking; flakes,
        # flour, pasta, instant porridge and snacks are different products.
        "buckwheat": frozenset(
            (
                ("vločky",),
                ("vlocky",),
                ("múka",),
                ("muka",),
                ("cestoviny",),
                ("rezance",),
                ("instantná",),
                ("instantna",),
                ("kaša",),
                ("kasa",),
                ("chlebíky",),
                ("chlebiky",),
                ("burizony",),
                ("puffed",),
                ("s",),
                ("so",),
            )
        ),
        # Wave 2, batch 9: a fresh ginger root only; ground, pickled or
        # candied ginger and ginger drinks are different products.
        "ginger": frozenset(
            (
                ("mletý",),
                ("mlety",),
                ("sušený",),
                ("suseny",),
                ("nakladaný",),
                ("nakladany",),
                ("sushi",),
                ("kandizovaný",),
                ("kandizovany",),
                ("pasta",),
                ("pyré",),
                ("pyre",),
                ("čaj",),
                ("caj",),
                ("sirup",),
                ("nápoj",),
                ("napoj",),
            )
        ),
        # Plain smooth or crunchy peanut butter; flavoured, protein or
        # sweetened spreads have a different composition.
        "peanut_butter": frozenset(
            (
                ("s",),
                ("so",),
                ("čokoládou",),
                ("cokoladou",),
                ("čokoládový",),
                ("cokoladovy",),
                ("kakaom",),
                ("medom",),
                ("proteínové",),
                ("proteinove",),
                ("proteínový",),
                ("proteinovy",),
                ("sladené",),
                ("sladene",),
            )
        ),
        # Wave 2, batch 10: high-protein dishes.
        # A raw pork tenderloin; other species, smoked, marinated, stuffed
        # or ready-cooked products are different foods.
        "pork_tenderloin": frozenset(
            (
                ("hovädzia",),
                ("hovadzia",),
                ("morčacia",),
                ("morcacia",),
                ("kuracia",),
                ("údená",),
                ("udena",),
                ("marinovaná",),
                ("marinovana",),
                ("plnená",),
                ("plnena",),
                ("pečená",),
                ("pecena",),
                ("grilovaná",),
                ("grilovana",),
                ("v", "slanine"),
                ("s",),
                ("so",),
            )
        ),
        # Liquid pasteurised egg whites; dried powder, meringue or protein
        # drinks are not a raw egg-white substitute.
        "egg_white": frozenset(
            (
                ("sušené",),
                ("susene",),
                ("sušený",),
                ("suseny",),
                ("prášok",),
                ("prasok",),
                ("prášku",),
                ("prasku",),
                ("nápoj",),
                ("napoj",),
                ("pena",),
                ("pusinky",),
            )
        ),
    }
)


class DietTag(str, Enum):
    VEGETARIAN = "vegetarian"
    VEGAN = "vegan"


@dataclass(frozen=True)
class NutritionPer100:
    kcal: Decimal
    protein_g: Decimal
    fat_g: Decimal
    carbs_g: Decimal
    source: str
    verified_on: date


@dataclass(frozen=True)
class Ingredient:
    id: str
    name: str
    synonyms: Sequence[str]
    category: str
    roles: frozenset[str]
    diet_tags: frozenset[DietTag]
    allergens: Sequence[str]
    edible_ratio: Decimal
    grams_per_piece: Decimal | None
    density_g_per_ml: Decimal | None
    nutrition: NutritionPer100


def normalize_name(text: str) -> str:
    """Return the exact alias key without stemming or fuzzy matching."""
    return " ".join(unicodedata.normalize("NFKC", text).split()).casefold()


def product_family(ingredient_id: str) -> frozenset[str] | None:
    return next(
        (family for family in PRODUCT_FAMILIES if ingredient_id in family),
        None,
    )


def product_family_shared_forms(ingredient_id: str) -> frozenset[str]:
    family = product_family(ingredient_id)
    if family is None:
        return frozenset()
    return PRODUCT_FAMILY_SHARED_FORMS[family]


def product_family_ambiguous_offer_forms(ingredient_id: str) -> frozenset[str]:
    family = product_family(ingredient_id)
    if family is None:
        return frozenset()
    return PRODUCT_FAMILY_AMBIGUOUS_OFFER_FORMS.get(family, frozenset())


def ingredient_ambiguous_offer_forms(ingredient_id: str) -> frozenset[str]:
    return INGREDIENT_AMBIGUOUS_OFFER_FORMS.get(ingredient_id, frozenset())


def ingredient_forbidden_offer_qualifiers(
    ingredient_id: str,
) -> frozenset[tuple[str, ...]]:
    return INGREDIENT_FORBIDDEN_OFFER_QUALIFIERS.get(ingredient_id, frozenset())


def build_alias_index(ingredients: Iterable[Ingredient]):
    aliases = {}
    for item in ingredients:
        for position, alias in enumerate((item.name, *item.synonyms)):
            key = normalize_name(alias)
            if key in aliases:
                previous_item, previous_is_synonym = aliases[key]
                if position > 0 or previous_is_synonym:
                    raise ValueError(f"duplicitné synonymum: {alias}")
                raise ValueError(f"duplicitný názov: {alias}")
            aliases[key] = (item, position > 0)
    return MappingProxyType({key: value[0] for key, value in aliases.items()})


def _validate_ingredient(item: Ingredient) -> None:
    if not item.id.strip():
        raise ValueError("ID suroviny nesmie byť prázdne")
    if not normalize_name(item.name):
        raise ValueError("názov suroviny nesmie byť prázdny")
    if any(not normalize_name(value) for value in item.synonyms):
        raise ValueError("synonymum suroviny nesmie byť prázdne")
    unknown_roles = item.roles - ALLOWED_ROLES
    if not item.roles or unknown_roles:
        raise ValueError(f"neznáma rola suroviny: {', '.join(sorted(unknown_roles))}")
    if DietTag.VEGAN in item.diet_tags and DietTag.VEGETARIAN not in item.diet_tags:
        raise ValueError("vegan surovina musí byť aj vegetarian")

    if not item.edible_ratio.is_finite() or not Decimal("0") < item.edible_ratio <= 1:
        raise ValueError("jedlý podiel musí byť v intervale (0, 1]")
    for value, label in (
        (item.grams_per_piece, "gramov na kus"),
        (item.density_g_per_ml, "hustota"),
    ):
        if value is not None and (not value.is_finite() or value <= 0):
            raise ValueError(f"{label} musí byť kladná hodnota")

    nutrition_values = (
        item.nutrition.kcal,
        item.nutrition.protein_g,
        item.nutrition.fat_g,
        item.nutrition.carbs_g,
    )
    if any(not value.is_finite() for value in nutrition_values):
        raise ValueError("výživové hodnoty musia byť konečné čísla")
    if any(value < 0 for value in nutrition_values[1:]):
        raise ValueError("výživové makrá nesmú byť záporné")
    if item.nutrition.kcal > 0 and all(value == 0 for value in nutrition_values[1:]):
        raise ValueError("výživové makrá nemôžu byť všetky nulové")
    zero_energy_mineral = item.roles == {"seasoning"} and all(
        value == 0 for value in nutrition_values
    )
    if item.nutrition.kcal <= 0 and not zero_energy_mineral:
        raise ValueError("výživová energia musí byť kladná")
    if not item.nutrition.source.strip():
        raise ValueError("zdroj výživových hodnôt nesmie byť prázdny")


class IngredientCatalog:
    def __init__(self, ingredients: Iterable[Ingredient]):
        values = tuple(ingredients)
        for item in values:
            _validate_ingredient(item)
        ids = [item.id for item in values]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicitné ID suroviny")
        self._values = values
        self._by_id = MappingProxyType({item.id: item for item in values})
        self._by_alias = build_alias_index(values)

    def all(self) -> tuple[Ingredient, ...]:
        return self._values

    def by_id(self, ingredient_id: str) -> Ingredient:
        return self._by_id[ingredient_id]

    def resolve(self, text: str) -> Ingredient | None:
        return self._by_alias.get(normalize_name(text))


def _decimal(value, label: str) -> Decimal:
    try:
        return Decimal(str(value))
    except (DecimalException, TypeError, ValueError) as exc:
        raise ValueError(f"{label} musí byť číslo") from exc


def _optional_decimal(value, label: str) -> Decimal | None:
    return None if value is None else _decimal(value, label)


def _json_object_without_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicitný JSON kľúč: {key}")
        result[key] = value
    return result


def _load_strict_json(path: Path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=_json_object_without_duplicates)


def _object(value, label: str) -> dict:
    if type(value) is not dict:
        raise ValueError(f"{label} musí byť objekt")
    return value


def _exact_keys(value: dict, expected: frozenset[str], label: str) -> None:
    actual = set(value)
    if actual == expected:
        return
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    details = []
    if missing:
        details.append("chýba " + ", ".join(missing))
    if extra:
        details.append("navyše " + ", ".join(extra))
    raise ValueError(f"neplatná schéma {label}: {'; '.join(details)}")


def _text(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} nesmie byť prázdny text")
    return value


def _texts(value, label: str) -> tuple[str, ...]:
    if type(value) is not list:
        raise ValueError(f"{label} musí byť zoznam")
    return tuple(_text(item, label) for item in value)


def _ingredient_from_json(value) -> Ingredient:
    payload = _object(value, "suroviny")
    _exact_keys(payload, INGREDIENT_KEYS, "suroviny")
    nutrition = _object(payload["nutrition"], "výživových údajov")
    _exact_keys(nutrition, NUTRITION_KEYS, "výživových údajov")
    tags = frozenset(
        DietTag(tag) for tag in _texts(payload["diet_tags"], "diet tags")
    )
    if DietTag.VEGAN in tags and DietTag.VEGETARIAN not in tags:
        raise ValueError("vegan surovina musí byť aj vegetarian")
    verified_on = _text(nutrition["verified_on"], "dátum overenia")
    try:
        verified_date = date.fromisoformat(verified_on)
    except ValueError as exc:
        raise ValueError("dátum overenia musí byť ISO dátum") from exc
    return Ingredient(
        id=_text(payload["id"], "ID suroviny"),
        name=_text(payload["name"], "názov suroviny"),
        synonyms=_texts(payload["synonyms"], "synonymá"),
        category=_text(payload["category"], "kategória suroviny"),
        roles=frozenset(_texts(payload["roles"], "roly suroviny")),
        diet_tags=tags,
        allergens=_texts(payload["allergens"], "alergény"),
        edible_ratio=_decimal(payload["edible_ratio"], "jedlý podiel"),
        grams_per_piece=_optional_decimal(payload["grams_per_piece"], "gramov na kus"),
        density_g_per_ml=_optional_decimal(payload["density_g_per_ml"], "hustota"),
        nutrition=NutritionPer100(
            kcal=_decimal(nutrition["kcal"], "výživová energia"),
            protein_g=_decimal(nutrition["protein_g"], "výživové bielkoviny"),
            fat_g=_decimal(nutrition["fat_g"], "výživové tuky"),
            carbs_g=_decimal(nutrition["carbs_g"], "výživové sacharidy"),
            source=_text(nutrition["source"], "zdroj výživových hodnôt"),
            verified_on=verified_date,
        ),
    )


def load_ingredient_catalog(path=None) -> IngredientCatalog:
    source_path = DEFAULT_CATALOG_PATH if path is None else Path(path)
    payload = _object(_load_strict_json(source_path), "katalógu")
    _exact_keys(payload, CATALOG_KEYS, "katalógu")
    if (
        type(payload["catalog_version"]) is not int
        or payload["catalog_version"] != SUPPORTED_CATALOG_VERSION
    ):
        raise ValueError(
            f"catalog_version musí byť podporovaná verzia {SUPPORTED_CATALOG_VERSION}"
        )
    if payload["nutrition_basis"] != SUPPORTED_NUTRITION_BASIS:
        raise ValueError(
            f"nutrition_basis musí byť presne {SUPPORTED_NUTRITION_BASIS!r}"
        )
    ingredients = payload["ingredients"]
    if type(ingredients) is not list:
        raise ValueError("ingredients musí byť zoznam")
    return IngredientCatalog(_ingredient_from_json(value) for value in ingredients)
