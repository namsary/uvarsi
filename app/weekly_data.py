from datetime import date, timedelta

try:
    from .offer_data import (
        ALLOWED_STORES, CURRENT_COLLECTION_DATA_VERSION, MAX_FLYER_VALIDITY_DAYS,
        canonical_offer_key,
        detect_offer_key_collision, migrate_akcie_schema,
        offer_key_matches, validate_offer,
    )
    from .offer_data import _offer_facts as _offer_facts
except ImportError:
    from offer_data import (
        ALLOWED_STORES, CURRENT_COLLECTION_DATA_VERSION, MAX_FLYER_VALIDITY_DAYS,
        canonical_offer_key,
        detect_offer_key_collision, migrate_akcie_schema,
        offer_key_matches, validate_offer,
    )
    from offer_data import _offer_facts as _offer_facts


STATUS_TABLE = "zber_stav"

# Rovnaká ponuka pozbieraná v dvoch týždňových priehradkách sa nesmie
# používateľovi ukázať dvakrát. Identitu tvoria overené fakty BEZ `tyzden`.
_DEDUP_FIELDS = (
    "obchod", "source_url", "source_page", "nazov", "jednotka",
    "cena", "povodna", "kategoria", "zlava", "valid_from", "valid_to",
    "cena_s_kartou", "zlava_s_kartou", "vernostny_program", "minimalny_nakup",
    "podmienka_s_kartou",
)


def current_monday(today: date | None = None) -> str:
    """Priehradka, do ktorej zber ZAPISUJE (nie podľa čoho sa číta)."""
    today = today or date.today()
    return (today - timedelta(days=today.weekday())).isoformat()


def current_verified_offers(con, stores, today: date | None = None):
    """Ponuky, ktoré DNES naozaj platia — bez ohľadu na týždeň zberu.

    Slovenské letáky bežia typicky štvrtok–streda. Keby sme filtrovali podľa
    `tyzden` (pondelok dňa zberu), platný zvyšok letáka (po, ut, st) by v
    pondelok zmizol a appka by až do ďalšieho behu zbierača nemala nič.
    O viditeľnosti rozhoduje výhradne platnosť samotného letáka.
    """
    stores = [store for store in stores if store in ALLOWED_STORES]
    if not stores:
        return []

    migrate_akcie_schema(con)
    today = today or date.today()
    stamp = today.isoformat()
    marks = ",".join("?" for _ in stores)
    cursor = con.execute(
        f"""SELECT * FROM akcie
            WHERE obchod IN ({marks})
              AND valid_from IS NOT NULL AND valid_to IS NOT NULL
              AND valid_from <= ? AND ? <= valid_to
            ORDER BY cena""",
        (*stores, stamp, stamp),
    )
    columns = [column[0] for column in cursor.description]
    newest, order = {}, []
    for row in cursor.fetchall():
        offer = dict(row) if hasattr(row, "keys") else dict(zip(columns, row))
        try:
            validate_offer(offer)
            valid_from = date.fromisoformat(offer["valid_from"])
            valid_to = date.fromisoformat(offer["valid_to"])
            if (valid_to - valid_from).days + 1 > MAX_FLYER_VALIDITY_DAYS:
                continue
            # Predobraz kľúča si necháme — o chvíľu z neho ide kontrola kolízie
            # a rátať ho druhýkrát by bol hash navyše pri každej požiadavke.
            facts = _offer_facts(offer["tyzden"], offer)
            # Uznávame krátky aj starý celý kľúč. Riadky pozbierané pred
            # skrátením tak neprestanú platiť zo dňa na deň, a keďže sa `akcie`
            # aj tak prepisujú každý týždeň, samy dobehnú na krátky tvar.
            if not offer_key_matches(offer.get("offer_key"), offer["tyzden"], offer):
                continue
        except ValueError:
            continue
        if not offer["valid_from"] <= stamp <= offer["valid_to"]:
            continue
        # Von ide vždy krátky tvar, nech je v databáze čokoľvek — prompt aj plán
        # tak vidia jeden jediný tvar identifikátora.
        offer["offer_key"] = canonical_offer_key(offer["offer_key"])
        identity = tuple(offer.get(field) for field in _DEDUP_FIELDS)
        previous = newest.get(identity)
        if previous is None:
            newest[identity] = (offer["tyzden"], offer, facts)
            order.append(identity)
        elif offer["tyzden"] > previous[0]:
            newest[identity] = (offer["tyzden"], offer, facts)
    survivors = [newest[identity] for identity in order]
    # Posledná záchranná sieť tesne pred promptom: keby sa dva rôzne výrobky
    # predsa len stretli na jednom kľúči, model by dostal dvojznačný katalóg a
    # používateľ reálnu cenu pri cudzom výrobku. Radšej hlasno spadnúť.
    detect_offer_key_collision((offer["offer_key"], facts) for _, offer, facts in survivors)
    return [offer for _, offer, _ in survivors]


def offers_for_current_week(con, stores: list[str], today: date | None = None):
    return current_verified_offers(con, stores, today)


# Rovnaké okno ako KAUFLAND_UPCOMING_PRESTAGE_DAYS v zbierači.
UPCOMING_PRESTAGE_DAYS = 3


def upcoming_leaflet_is_staged(
    con, store: str, today: date | None = None, *, within_days: int = UPCOMING_PRESTAGE_DAYS,
) -> bool:
    """True, keď má obchod v stagingu ďalší leták so začiatkom do within_days dní."""
    if store not in ALLOWED_STORES or within_days <= 0:
        return False
    today = today or date.today()
    week = current_monday(today)
    horizon = (today + timedelta(days=within_days)).isoformat()
    stamp = today.isoformat()
    try:
        status = con.execute(
            """SELECT stav, pocet, data_version, failure_kind, valid_from, valid_to
               FROM zber_staging_stav WHERE tyzden=? AND obchod=?""",
            (week, store),
        ).fetchone()
    except Exception:
        return False
    if status is None:
        return False
    stav = status[0] if not hasattr(status, "keys") else status["stav"]
    pocet = status[1] if not hasattr(status, "keys") else status["pocet"]
    data_version = status[2] if not hasattr(status, "keys") else status["data_version"]
    failure_kind = status[3] if not hasattr(status, "keys") else status["failure_kind"]
    valid_from = status[4] if not hasattr(status, "keys") else status["valid_from"]
    valid_to = status[5] if not hasattr(status, "keys") else status["valid_to"]
    if stav != "ok" or failure_kind is not None:
        return False
    if int(data_version or 0) < CURRENT_COLLECTION_DATA_VERSION:
        return False
    try:
        start = date.fromisoformat(valid_from)
        end = date.fromisoformat(valid_to)
    except (TypeError, ValueError):
        return False
    if not today < start <= today + timedelta(days=within_days) or end < start:
        return False
    try:
        count = con.execute(
            """SELECT COUNT(*) FROM akcie_staging
               WHERE tyzden=? AND obchod=?
                 AND valid_from IS NOT NULL AND valid_to IS NOT NULL
                 AND valid_from > ? AND valid_from <= ?
                 AND valid_to >= valid_from
                 AND (julianday(valid_to) - julianday(valid_from) + 1) <= ?""",
            (week, store, stamp, horizon, MAX_FLYER_VALIDITY_DAYS),
        ).fetchone()[0]
    except Exception:
        return False
    return int(count or 0) >= 20 and int(pocet or 0) >= 20


def _has_status_table(con) -> bool:
    return bool(
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (STATUS_TABLE,)
        ).fetchone()
    )


def collection_outcomes(con, today: date | None = None, week: str | None = None) -> dict:
    """Výsledok zberu pre každý obchod zvlášť; {} keď to DB nevie povedať."""
    if not _has_status_table(con):
        return {}
    status_columns = {
        row[1] for row in con.execute(f"PRAGMA table_info({STATUS_TABLE})")
    }
    if "data_version" not in status_columns:
        return {}
    week = week or current_monday(today)
    cursor = con.execute(
        f"SELECT obchod, stav, pocet, detail, data_version, updated FROM {STATUS_TABLE} WHERE tyzden=?",
        (week,),
    )
    columns = [column[0] for column in cursor.description]
    outcomes = {}
    for row in cursor.fetchall():
        record = dict(row) if hasattr(row, "keys") else dict(zip(columns, row))
        outcomes[record["obchod"]] = record
    return outcomes


def stores_missing_this_week(con, stores, today: date | None = None) -> list[str]:
    """Obchody bez úspešne pozbieraného letáka, ktorý platí práve dnes.

    Stav zberu patrí priehradke, do ktorej sa leták zapísal. Leták zo štvrtka
    môže byť stále platný po pondelkovom preklopení kalendárneho týždňa, preto
    sa stav musí párovať s ``akcie.tyzden`` platnej ponuky, nie nasilu s
    dnešným pondelkom. Samotný starý stav bez dnes platnej ponuky nestačí.
    """
    stores = [store for store in stores if store in ALLOWED_STORES]
    if not stores or not _has_status_table(con):
        return sorted(stores)
    status_columns = {
        row[1] for row in con.execute(f"PRAGMA table_info({STATUS_TABLE})")
    }
    if "data_version" not in status_columns:
        return sorted(stores)

    valid_buckets = {
        (row["obchod"], row["tyzden"])
        for row in current_verified_offers(con, stores, today)
    }
    marks = ",".join("?" for _ in stores)
    healthy_buckets = {
        (row[0], row[1])
        for row in con.execute(
            f"""SELECT obchod, tyzden FROM {STATUS_TABLE}
                WHERE obchod IN ({marks}) AND stav='ok'
                  AND COALESCE(data_version, 0) >= ?""",
            (*stores, CURRENT_COLLECTION_DATA_VERSION),
        )
    }
    return sorted(
        store for store in stores
        if not any(
            candidate in healthy_buckets
            for candidate in valid_buckets
            if candidate[0] == store
        )
    )
