"""Neúplný zber sa musí dobehnúť, aj keď celkový počet akcií je vysoký.

Regresia 21. 8. 2026: zber Lidlu zlyhal, Kaufland a Tesco spolu dali 431 akcií.
Dozorca kontroloval len celkový počet (prah 30), ten bol splnený — a Lidl sa
už do konca týždňa nedobehol. Používateľ, ktorý má v nastavení všetky tri
obchody, dostal plán bez Lidlu a nedozvedel sa o tom.
"""
import re
import sqlite3
from pathlib import Path

import pytest


DOZORCA = Path(__file__).resolve().parent.parent / "hetzner" / "dozorca.sh"
OBCHODY = ("Kaufland", "Tesco", "Lidl")


@pytest.fixture(scope="module")
def skript() -> str:
    return DOZORCA.read_text(encoding="utf-8")


def _dotaz_na_neuplny_zber(skript: str, today: str = "2026-08-18") -> str:
    """Vytiahne zo skriptu SQL, ktorým zisťuje chýbajúce obchody.

    Berie posledný reťazec v úvodzovkách pred `2>/dev/null` — prvý je cesta
    k databáze, druhý je samotný dotaz.
    """
    m = re.search(r'STAGED_CHYBA=\$\(sqlite3\s+"[^"]*"\s*\\?\s*"(.*?)"\s*\\?\s*\n?\s*2>',
                  skript, re.S)
    assert m, "dozorca musí zisťovať neúspešné zbery samostatným SQL dotazom"
    return (
        m.group(1)
        .replace("\n", " ")
        .replace("$TODAY", today)
        .replace("$MIN_OFFERS_PER_STORE", "10")
        .replace("$PRESTAGE_DAYS", "3")
    )


def test_old_collection_data_version_forces_one_safe_recollection(tmp_path, skript):
    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE zber_staging_stav (tyzden TEXT, obchod TEXT, stav TEXT, pocet INTEGER, data_version INTEGER, failure_kind TEXT)"
    )
    con.execute("CREATE TABLE akcie_staging (tyzden TEXT, obchod TEXT, valid_from TEXT, valid_to TEXT)")
    con.executemany(
        "INSERT INTO zber_staging_stav (tyzden,obchod,stav,pocet,data_version) VALUES (?,?,?,?,?)",
        [("2026-08-31", store, "ok", 40, 1) for store in OBCHODY],
    )
    con.executemany(
        "INSERT INTO akcie_staging VALUES (?,?,?,?)",
        [("2026-08-31", store, "2026-09-03", "2026-09-09") for store in OBCHODY for _ in range(10)],
    )
    con.commit()

    dotaz = _dotaz_na_neuplny_zber(skript, "2026-09-06").replace(
        "$MON_ISO", "2026-08-31"
    )
    assert con.execute(dotaz).fetchone()[0] == 3

    con.execute("UPDATE zber_staging_stav SET data_version=2")
    con.commit()
    assert con.execute(dotaz).fetchone()[0] == 0
    con.close()


def test_dozorca_checks_for_missing_stores_not_only_total_count(skript):
    assert "STAGED_CHYBA" in skript, (
        "dozorca musí kontrolovať stav zberu, nie iba prítomnosť jedného riadka"
    )
    assert re.search(r'STAGED_CHYBA[^\n]*-gt 0', skript), (
        "neúspešný alebo chýbajúci zber musí spustiť zber rovnako ako nízky počet"
    )


def test_all_three_stores_are_covered_by_the_check(skript):
    dotaz = _dotaz_na_neuplny_zber(skript)
    for obchod in OBCHODY:
        assert obchod in dotaz, f"kontrola musí zahŕňať {obchod}"
    assert "zber_staging_stav" in dotaz and "stav='ok'" in dotaz.replace(" ", ""), (
        "jeden náhodný riadok akcie_staging nestačí — každý obchod musí mať úspešný stav zberu"
    )


def test_query_finds_failed_store_even_when_each_store_has_some_rows(tmp_path, skript):
    """Aj 28+1+1 riadkov je neúplný zber, keď Lidl skončil stavom fail."""
    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE zber_staging_stav (tyzden TEXT, obchod TEXT, stav TEXT, pocet INTEGER, data_version INTEGER, failure_kind TEXT)")
    con.execute("CREATE TABLE akcie_staging (tyzden TEXT, obchod TEXT, valid_from TEXT, valid_to TEXT)")
    con.executemany("INSERT INTO zber_staging_stav (tyzden,obchod,stav,pocet,data_version) VALUES (?,?,?,?,?)", [
        ("2026-08-17", "Kaufland", "ok", 28, 2),
        ("2026-08-17", "Tesco", "ok", 1, 2),
        ("2026-08-17", "Lidl", "fail", 1, 2),
    ])
    con.executemany(
        "INSERT INTO akcie_staging VALUES (?,?,?,?)",
        [("2026-08-17", store, "2026-08-17", "2026-08-23") for store in OBCHODY for _ in range(10)],
    )
    con.commit()

    dotaz = _dotaz_na_neuplny_zber(skript).replace("$MON_ISO", "2026-08-17")
    chyba = con.execute(dotaz).fetchone()[0]
    assert chyba == 1, "musí nájsť práve jeden neúspešný obchod (Lidl)"

    con.execute("UPDATE zber_staging_stav SET stav='ok', pocet=75 WHERE obchod='Lidl'")
    con.commit()
    assert con.execute(dotaz).fetchone()[0] == 0, (
        "po doplnení Lidlu už nesmie hlásiť nič chýbajúce"
    )
    con.close()


def test_previous_week_data_does_not_hide_a_missing_store(tmp_path, skript):
    """Minulotýždňový Lidl nesmie vyzerať ako splnená podmienka."""
    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE zber_staging_stav (tyzden TEXT, obchod TEXT, stav TEXT, pocet INTEGER, data_version INTEGER, failure_kind TEXT)")
    con.execute("CREATE TABLE akcie_staging (tyzden TEXT, obchod TEXT, valid_from TEXT, valid_to TEXT)")
    con.executemany("INSERT INTO zber_staging_stav (tyzden,obchod,stav,pocet,data_version) VALUES (?,?,?,?,?)", [
        ("2026-08-17", "Kaufland", "ok", 100, 2),
        ("2026-08-17", "Tesco", "ok", 100, 2),
        ("2026-08-10", "Lidl", "ok", 100, 2),
    ])
    con.executemany(
        "INSERT INTO akcie_staging VALUES (?,?,?,?)",
        [("2026-08-17", store, "2026-08-17", "2026-08-23") for store in OBCHODY for _ in range(10)],
    )
    con.commit()
    dotaz = _dotaz_na_neuplny_zber(skript).replace("$MON_ISO", "2026-08-17")
    assert con.execute(dotaz).fetchone()[0] == 1
    con.close()

def test_dozorca_rebuilds_even_date_current_landing_from_old_offer_schema(skript):
    assert "landing_data_is_verified_current" in skript


def test_dozorca_rebuilds_date_current_landing_when_receipt_no_longer_matches_db(skript):
    assert "public_receipt_matches_verified_offers" in Path(
        "hetzner/refresh_blocek.py"
    ).read_text(encoding="utf-8")


def test_structural_block_is_released_when_collection_revision_changes(skript):
    assert "ZBER_REV" in skript
    assert "DATOVY_STAV=\"${STAGED_POCET:-0}:${STAGED_CHYBA:-3}:${ZBER_REV:-0}\"" in skript
    assert '[ "$BLOKNUTE_NA" = "$DATOVY_STAV" ]' in skript
    assert re.search(r'zapis_stav "\$TODAY \$FAILS \$DATOVY_STAV[^\"]*"', skript)




def test_expired_offers_trigger_new_collection_inside_same_monday_week(tmp_path, skript):
    """Štvrtkový leták sa musí zbierať aj po úspešnom pondelkovom behu."""
    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE zber_staging_stav (tyzden TEXT, obchod TEXT, stav TEXT, pocet INTEGER, data_version INTEGER, failure_kind TEXT)")
    con.execute("CREATE TABLE akcie_staging (tyzden TEXT, obchod TEXT, valid_from TEXT, valid_to TEXT)")
    con.executemany(
        "INSERT INTO zber_staging_stav (tyzden,obchod,stav,pocet,data_version) VALUES (?,?,?,?,?)",
        [("2026-08-31", store, "ok", 40, 2) for store in OBCHODY],
    )
    con.executemany(
        "INSERT INTO akcie_staging VALUES (?,?,?,?)",
        [
            ("2026-08-31", store, "2026-08-27", "2026-09-02")
            for store in OBCHODY
            for _ in range(12)
        ],
    )
    con.commit()

    dotaz = _dotaz_na_neuplny_zber(skript, "2026-09-03").replace(
        "$MON_ISO", "2026-08-31"
    )
    assert con.execute(dotaz).fetchone()[0] == 3

    con.executemany(
        "INSERT INTO akcie_staging VALUES (?,?,?,?)",
        [
            ("2026-08-31", store, "2026-09-03", "2026-09-09")
            for store in OBCHODY
            for _ in range(10)
        ],
    )
    con.commit()
    assert con.execute(dotaz).fetchone()[0] == 0
    con.close()


def test_monday_flip_requests_a_fresh_stage_for_all_stores(tmp_path, skript):
    """Dozorca vyžiada nový staging; presné opätovné použitie rozhodne zberač."""
    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE zber_staging_stav (tyzden TEXT, obchod TEXT, stav TEXT, pocet INTEGER, data_version INTEGER, failure_kind TEXT)")
    con.execute("CREATE TABLE akcie_staging (tyzden TEXT, obchod TEXT, valid_from TEXT, valid_to TEXT)")
    con.executemany("INSERT INTO zber_staging_stav (tyzden,obchod,stav,pocet,data_version) VALUES (?,?,?,?,?)", [
        ("2026-08-31", "Kaufland", "ok", 40, 2),
        ("2026-08-31", "Tesco", "ok", 40, 2),
        ("2026-08-31", "Lidl", "ok", 40, 2),
    ])
    con.executemany("INSERT INTO akcie_staging VALUES (?,?,?,?)", [
        ("2026-08-31", store, "2026-09-03", "2026-09-09")
        for store in ("Kaufland", "Tesco") for _ in range(10)
    ])
    con.executemany("INSERT INTO akcie_staging VALUES (?,?,?,?)", [
        ("2026-08-31", "Lidl", "2026-08-31", "2026-09-06")
        for _ in range(10)
    ])
    con.commit()

    dotaz = _dotaz_na_neuplny_zber(skript, "2026-09-07").replace(
        "$MON_ISO", "2026-09-07"
    )
    assert con.execute(dotaz).fetchone()[0] == 3
    con.close()


def test_upcoming_staged_leaflet_within_three_days_is_not_incomplete(tmp_path, skript):
    """Sviatočná medzera: budúci leták v stagingu nesmie spustiť platený zber."""
    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE zber_staging_stav (tyzden TEXT, obchod TEXT, stav TEXT, pocet INTEGER, data_version INTEGER, failure_kind TEXT)")
    con.execute("CREATE TABLE akcie_staging (tyzden TEXT, obchod TEXT, valid_from TEXT, valid_to TEXT)")
    con.executemany(
        "INSERT INTO zber_staging_stav (tyzden,obchod,stav,pocet,data_version) VALUES (?,?,?,?,?)",
        [
            ("2026-12-28", "Kaufland", "ok", 10, 2),
            ("2026-12-28", "Tesco", "ok", 10, 2),
            ("2026-12-28", "Lidl", "ok", 10, 2),
        ],
    )
    con.executemany(
        "INSERT INTO akcie_staging VALUES (?,?,?,?)",
        [("2026-12-28", "Kaufland", "2027-01-02", "2027-01-06") for _ in range(10)]
        + [("2026-12-28", store, "2026-12-31", "2027-01-06") for store in ("Tesco", "Lidl") for _ in range(10)],
    )
    con.commit()
    dotaz = _dotaz_na_neuplny_zber(skript, "2027-01-01").replace("$MON_ISO", "2026-12-28")
    assert con.execute(dotaz).fetchone()[0] == 0
    con.close()


def test_missing_store_without_upcoming_stage_stays_incomplete(tmp_path, skript):
    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE zber_staging_stav (tyzden TEXT, obchod TEXT, stav TEXT, pocet INTEGER, data_version INTEGER, failure_kind TEXT)")
    con.execute("CREATE TABLE akcie_staging (tyzden TEXT, obchod TEXT, valid_from TEXT, valid_to TEXT)")
    con.executemany(
        "INSERT INTO zber_staging_stav (tyzden,obchod,stav,pocet,data_version) VALUES (?,?,?,?,?)",
        [
            ("2026-12-28", "Kaufland", "ok", 10, 2),
            ("2026-12-28", "Tesco", "ok", 10, 2),
            ("2026-12-28", "Lidl", "ok", 10, 2),
        ],
    )
    con.executemany(
        "INSERT INTO akcie_staging VALUES (?,?,?,?)",
        [("2026-12-28", store, "2026-12-31", "2027-01-06") for store in ("Tesco", "Lidl") for _ in range(10)],
    )
    con.commit()
    dotaz = _dotaz_na_neuplny_zber(skript, "2027-01-01").replace("$MON_ISO", "2026-12-28")
    assert con.execute(dotaz).fetchone()[0] == 1
    con.close()
