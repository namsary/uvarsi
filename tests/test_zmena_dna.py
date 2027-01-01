"""Regresia: po zmene slovenského dňa sa aktuálne letáky zverejnia bez čakania
na hodinový cron (28. 12. 2026 chýbal Lidl, predtým Kaufland)."""
import datetime
import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from app import zmena_dna as rollover
from tests.test_zbierac_akcii import prepared_collection, valid_offer

collector = rollover.collector
ROOT = Path(__file__).resolve().parents[1]
UTC = datetime.timezone.utc


def epoch(value):
    return int(datetime.datetime.fromisoformat(value).replace(tzinfo=UTC).timestamp())


def leaflet(store, start, end, tag="new"):
    prepared = prepared_collection(store)
    manifest = dict(prepared.manifest)
    manifest.update({
        "source_identity": f"test:{store}:{start}:{tag}",
        "valid_from": start.isoformat(),
        "valid_to": end.isoformat(),
    })
    offers = []
    for index in range(1, 21):
        offer = valid_offer(store, index)
        offer.update(valid_from=start.isoformat(), valid_to=end.isoformat())
        offers.append(offer)
    result = collector.PreparedCollection(
        pages=prepared.pages,
        manifest=manifest,
        page_manifest={row["source_page"]: row for row in manifest["pages"]},
        provenance=collector.provenance_from_manifest(manifest),
    )
    return result, offers


class World:
    def __init__(self, tmp_path, monkeypatch):
        self.dir = tmp_path
        self.db = tmp_path / "uvarsi.db"
        self.mp = monkeypatch
        self.current = {}
        self.fallbacks = []
        self.publications = []
        self.receipt = False
        self.kaufland_calls = 0
        monkeypatch.setattr(collector, "DB", str(self.db))
        monkeypatch.setattr(collector.source_policy, "approved_source", lambda *_: True)
        for key, value in {
            "UVARSI_DIR": str(tmp_path),
            "UVARSI_DB": str(self.db),
            "UVARSI_LANDING_DATA": str(tmp_path / "landing.json"),
            "UVARSI_PUBLIC_INDEX": str(tmp_path / "index.html"),
            "UVARSI_DEPLOY_STATE_SCRIPT": str(tmp_path / "deploy.sh"),
        }.items():
            monkeypatch.setenv(key, value)
        monkeypatch.delenv("UVARSI_TODAY", raising=False)
        (tmp_path / ".nasadene_sha").write_text("a" * 40)
        con = collector.db()
        con.close()

        def prepare(store, today=None):
            day = today or self.day
            item = self.current.get(store)
            if item is None:
                raise collector.TransientCollectionError("zdroj nedostupný")
            prepared, _ = item
            if not prepared.provenance.valid_from <= day.isoformat() <= prepared.provenance.valid_to:
                raise collector.ManifestPreparationError("leták neplatí")
            return prepared

        def kaufland(today=None):
            self.kaufland_calls += 1
            item = self.current.get("kaufland")
            if item is None:
                raise ValueError("Kaufland nedostupný")
            current = [
                dict(o) for o in item[1]
                if o["valid_from"] <= today.isoformat() <= o["valid_to"]
            ]
            if current:
                return current
            horizon = (today + datetime.timedelta(days=3)).isoformat()
            upcoming = [
                dict(o) for o in item[1]
                if today.isoformat() < o["valid_from"] <= horizon
            ]
            if not upcoming:
                return []
            nearest = min(o["valid_from"] for o in upcoming)
            return [o for o in upcoming if o["valid_from"] == nearest]

        monkeypatch.setattr(collector, "prepare_store_collection", prepare)
        monkeypatch.setattr(collector, "official_kaufland_offers", kaufland)
        monkeypatch.setattr(
            collector, "zbieraj",
            lambda *_a, **_k: pytest.fail("bezplatná cesta nesmie čítať leták platene"),
        )
        monkeypatch.setattr(
            collector, "load_key",
            lambda: pytest.fail("bezplatná cesta nesmie načítať AI kľúč"),
        )

        world = self

        class FakeRuntime(rollover.Runtime):
            def receipt_current(self, lock=None):
                return world.receipt

            def publish_html(self, day, lock=None):
                return True

        self.runtime = FakeRuntime()

        def publish_free(runtime, day, check_daily, lock):
            status = rollover.stage_free(day, check_daily=check_daily)
            published = False
            if status["ready"]:
                con = collector.db()
                try:
                    published = collector.promote_staged_week(
                        con, rollover.week_of(day), today=day
                    )
                finally:
                    con.close()
                if published:
                    self.publications.append(day)
                    self.receipt = True
            return {
                "published": published,
                "kaufland_checked": status["kaufland_checked"],
            }

        monkeypatch.setattr(rollover, "publish_free", publish_free)
        original_run = subprocess.run

        def run(args, *a, **kw):
            if isinstance(args, list) and args[-1:] == ["run-supervisor"]:
                self.fallbacks.append(self.day)
                return subprocess.CompletedProcess(args, 1)
            return original_run(args, *a, **kw)

        monkeypatch.setattr(rollover.subprocess, "run", run)

    def at(self, value):
        self.mp.setenv("UVARSI_NOW_EPOCH", str(epoch(value)))
        self.day = rollover.now_and_day()[1]
        self.mp.setattr(collector, "business_day", lambda now=None: self.day)
        return self.day

    def prepare(self, start, stores=("kaufland", "tesco", "lidl"), cached=True):
        end = start + datetime.timedelta(days=6)
        con = collector.db()
        try:
            for store in stores:
                prepared, offers = leaflet(store, start, end)
                self.current[store] = (prepared, offers)
                if store != "kaufland" and cached:
                    self.cache(con, store, prepared, offers)
        finally:
            con.close()

    def cache(self, con, store, prepared, offers):
        manifest = prepared.manifest
        collector.zapis_do_kalendara(
            con, store.capitalize(), manifest,
            datetime.date.fromisoformat(manifest["valid_from"]) - datetime.timedelta(days=1),
        )
        key = (collector._identita_letaku(manifest), manifest["valid_from"], manifest["valid_to"])
        collector._uloz_vysledok_predcitania(
            con, store.capitalize(), key,
            stav="precitany",
            source_fingerprint=prepared.provenance.source_fingerprint,
            collector_kind=prepared.provenance.collector_kind,
            pocet=len(offers),
            offers_json=json.dumps(offers),
        )

    def publish_initial(self, day, stores=("kaufland", "tesco", "lidl"), end=None):
        con = collector.db()
        try:
            week = rollover.week_of(day)
            for store in ("kaufland", "tesco", "lidl"):
                prepared, offers = leaflet(store, day, end or day + datetime.timedelta(days=6), "old")
                collector.stage_store_collection(
                    con, week, store.capitalize(), offers, provenance=prepared.provenance
                )
                self.current[store] = (prepared, offers)
            assert collector.promote_staged_week(con, week, today=day)
            for store in ("kaufland", "tesco", "lidl"):
                if store not in stores:
                    con.execute("DELETE FROM akcie WHERE obchod=?", (store.capitalize(),))
                    con.execute("DELETE FROM zber_stav WHERE obchod=?", (store.capitalize(),))
                    con.execute("DELETE FROM akcie_staging WHERE obchod=?", (store.capitalize(),))
                    con.execute("DELETE FROM zber_staging_stav WHERE obchod=?", (store.capitalize(),))
            con.commit()
        finally:
            con.close()
        self.receipt = True

    def active(self):
        con = collector.db()
        try:
            return {
                row[0]: row[1]
                for row in con.execute(
                    """SELECT obchod, MIN(valid_from) FROM akcie
                       WHERE valid_from<=? AND ?<=valid_to GROUP BY obchod""",
                    (self.day.isoformat(), self.day.isoformat()),
                )
            }
        finally:
            con.close()

    def tick(self, deploy=False):
        return rollover.tick(self.runtime, deploy=deploy)


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


@pytest.mark.parametrize(
    "before,after,start",
    [
        # Zima: slovenská polnoc je 23:00 UTC predošlého dňa.
        ("2026-12-27T22:50:00", "2026-12-27T23:00:00", "2026-12-28"),
        # Leto: slovenská polnoc je 22:00 UTC.
        ("2027-06-27T21:50:00", "2027-06-27T22:00:00", "2027-06-28"),
        # Sviatočný posun na nedeľu.
        ("2026-12-26T22:50:00", "2026-12-26T23:00:00", "2026-12-27"),
        # Začiatok a koniec letného času.
        ("2027-03-27T22:50:00", "2027-03-27T23:00:00", "2027-03-28"),
        ("2027-10-30T21:50:00", "2027-10-30T22:00:00", "2027-10-31"),
        # Prechod roka.
        ("2026-12-31T22:50:00", "2026-12-31T23:00:00", "2027-01-01"),
    ],
)
def test_all_stores_are_published_at_slovak_midnight(world, before, after, start):
    start_day = datetime.date.fromisoformat(start)
    world.at(before)
    world.prepare(start_day)
    world.tick()
    assert world.active() == {}  # budúce ceny sa nezverejnia vopred
    world.fallbacks.clear()

    world.at(after)
    assert world.day == start_day
    world.tick()

    assert world.active() == {
        "Kaufland": start, "Tesco": start, "Lidl": start,
    }
    assert world.fallbacks == []
    calls = world.kaufland_calls
    world.tick()
    assert world.kaufland_calls == calls  # ďalší tick toho istého dňa nič nesťahuje


def test_deployment_immediately_fills_missing_lidl_without_paid_read(world):
    day = world.at("2026-12-27T23:40:00")
    world.publish_initial(day, stores=("kaufland", "tesco"))
    prepared, offers = leaflet("lidl", day, day + datetime.timedelta(days=6))
    world.current["lidl"] = (prepared, offers)
    con = collector.db()
    world.cache(con, "lidl", prepared, offers)
    con.close()
    world.mp.setattr(
        collector.naklady, "kredit_stav",
        lambda *_: {"vycerpany": True},
    )

    assert world.tick(deploy=True) == 0
    assert set(world.active()) == {"Kaufland", "Tesco", "Lidl"}
    assert world.fallbacks == []


def test_midweek_newer_prefetched_leaflet_replaces_overlapping_old_one(world):
    monday = world.at("2026-12-27T23:00:00")
    world.publish_initial(monday, end=monday + datetime.timedelta(days=6))
    world.tick()

    wednesday = world.at("2026-12-29T23:00:00")
    prepared, offers = leaflet("tesco", wednesday, wednesday + datetime.timedelta(days=6))
    world.current["tesco"] = (prepared, offers)
    con = collector.db()
    world.cache(con, "tesco", prepared, offers)
    con.close()
    k_prepared, k_offers = leaflet("kaufland", wednesday, wednesday + datetime.timedelta(days=3))
    world.current["kaufland"] = (k_prepared, k_offers)

    world.tick()
    active = world.active()
    assert active["Tesco"] == "2026-12-30"
    assert active["Kaufland"] == "2026-12-30"
    assert active["Lidl"] == "2026-12-28"
    assert world.fallbacks == []


def test_still_valid_previous_week_leaflet_is_carried_without_paid_read(world):
    previous = datetime.date(2026, 12, 23)
    world.at("2026-12-27T12:00:00")
    world.publish_initial(previous, end=datetime.date(2026, 12, 29))
    day = world.at("2026-12-27T23:00:00")
    world.prepare(day, stores=("kaufland", "lidl"))
    world.current.pop("tesco")  # Tesco bridge môže byť nedostupný

    world.tick()
    con = collector.db()
    try:
        current = dict(con.execute(
            "SELECT obchod, valid_from FROM zber_stav WHERE tyzden='2026-12-28' AND stav='ok'"
        ).fetchall())
    finally:
        con.close()
    assert current == {
        "Kaufland": "2026-12-28",
        "Tesco": "2026-12-23",
        "Lidl": "2026-12-28",
    }
    assert world.fallbacks == []


@pytest.mark.skipif(
    not hasattr(collector, "staged_upcoming_store_ready"),
    reason="sviatočná medzera Kauflandu je v oprave zberača",
)
def test_holiday_gap_stages_upcoming_kaufland_without_paid_fallback(world):
    start = datetime.date(2026, 12, 28)
    world.at("2026-12-28T12:00:00")
    world.publish_initial(start, end=datetime.date(2027, 1, 6))
    con = collector.db()
    try:
        con.execute("DELETE FROM akcie WHERE obchod='Kaufland'")
        con.execute("DELETE FROM zber_stav WHERE obchod='Kaufland'")
        con.execute("DELETE FROM akcie_staging WHERE obchod='Kaufland'")
        con.execute("DELETE FROM zber_staging_stav WHERE obchod='Kaufland'")
        con.commit()
    finally:
        con.close()

    gap = world.at("2027-01-01T12:00:00")
    prepared, offers = leaflet(
        "kaufland", datetime.date(2027, 1, 2), datetime.date(2027, 1, 6)
    )
    world.current["kaufland"] = (prepared, offers)

    world.tick()

    assert "Kaufland" not in world.active()
    assert set(world.active()) == {"Tesco", "Lidl"}
    assert world.fallbacks == []
    con = collector.db()
    try:
        staged = con.execute(
            "SELECT COUNT(*), MIN(valid_from) FROM akcie_staging "
            "WHERE obchod='Kaufland' AND tyzden=?",
            (rollover.week_of(gap),),
        ).fetchone()
    finally:
        con.close()
    assert tuple(staged) == (20, "2027-01-02")


@pytest.mark.parametrize("problem", ["expired", "future", "changed"])
def test_unusable_cached_leaflet_is_never_published(world, problem):
    day = world.at("2026-12-27T23:00:00")
    world.publish_initial(day, stores=("kaufland", "tesco"))
    if problem == "expired":
        start, end = day - datetime.timedelta(days=7), day - datetime.timedelta(days=1)
    elif problem == "future":
        start, end = day + datetime.timedelta(days=1), day + datetime.timedelta(days=7)
    else:
        start, end = day, day + datetime.timedelta(days=6)
    cached, offers = leaflet("lidl", start, end)
    con = collector.db()
    world.cache(con, "lidl", cached, offers)
    con.close()
    if problem == "changed":
        world.current["lidl"] = leaflet("lidl", start, end, tag="changed")
    else:
        world.current["lidl"] = (cached, offers)

    world.tick()
    assert "Lidl" not in world.active()
    assert set(world.active()) == {"Kaufland", "Tesco"}
    assert world.fallbacks == [day]


def test_retries_are_throttled_and_bounded_and_new_release_retries(world):
    world.at("2026-12-27T23:00:00")
    world.prepare(world.day, cached=False)
    start = datetime.datetime(2026, 12, 27, 23, 0)
    for minute in range(0, 10 * 60, 10):
        world.at((start + datetime.timedelta(minutes=minute)).isoformat())
        world.tick()
    assert len(world.fallbacks) == rollover.MAX_FALLBACK_ATTEMPTS
    state = json.loads((world.dir / ".zmena_dna_state").read_text())
    assert state["free_attempts"] == rollover.MAX_FREE_ATTEMPTS

    world.prepare(world.day)
    (world.dir / ".nasadene_sha").write_text("b" * 40)
    world.tick()
    assert set(world.active()) == {"Kaufland", "Tesco", "Lidl"}


def test_running_supervisor_is_not_duplicated(world):
    world.at("2026-12-27T23:00:00")
    world.prepare(world.day)
    with open(world.dir / ".dozorca.lock", "a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        world.tick()
        assert world.active() == {}
        assert not (world.dir / ".zmena_dna_state").exists()
    world.tick()
    assert set(world.active()) == {"Kaufland", "Tesco", "Lidl"}


def test_repeated_autumn_hour_does_not_repeat_daily_check(world):
    day = world.at("2027-10-30T22:00:00")
    world.prepare(day)
    world.tick()
    calls = world.kaufland_calls
    for instant in ("2027-10-31T00:30:00", "2027-10-31T01:30:00"):
        assert world.at(instant) == day
        world.tick()
    assert world.kaufland_calls == calls


@pytest.mark.parametrize("fetch_fails", [False, True])
def test_samopull_exit_starts_day_check_and_releases_its_lock(tmp_path, fetch_fails):
    script = (ROOT / "hetzner/samopull.sh").read_text()
    start = script.index("TMP=$(mktemp -d /tmp/uvarsi-pull.XXXXXX)")
    end = script.index("# --- 1. stiahni najnovší kód")
    block = script[start:end].replace("/var/log/uvarsi.log", str(tmp_path / "log"))
    (tmp_path / "log").touch()
    (tmp_path / "app").mkdir()
    (tmp_path / "app/zmena_dna.py").touch()
    marker = tmp_path / "called"
    (tmp_path / "uvarsi-deploy-state.sh").write_text(
        'case "$1" in\n'
        '    run-day-change)\n'
        f'      if [ -e /proc/$$/fd/9 ]; then echo locked > "{marker}"; '
        f'else echo "$1" > "{marker}"; fi;;\n'
        'esac\n'
    )
    lock = tmp_path / "pull.lock"
    harness = (
        f'DIR="{tmp_path}"\nexec 9>"{lock}"\nflock -n 9\n'
        + block
        + ("exit 1\n" if fetch_fails else "exit 0\n")
    )
    result = subprocess.run(["bash", "-c", harness], capture_output=True, text=True)
    assert result.returncode == (1 if fetch_fails else 0), result.stderr
    import time
    for _ in range(100):
        if marker.exists():
            break
        time.sleep(0.02)
    assert marker.read_text().strip() == "run-day-change"


def test_wrapper_refuses_day_change_when_payment_flags_are_invalid(tmp_path):
    env_file = tmp_path / "uvarsi.env"
    env_file.write_text("PLATBY_ZAPNUTE=1\nUVARSI_PAYMENTS_ENABLED=0\n")
    database = tmp_path / "uvarsi.db"
    database.touch()
    env = os.environ | {
        "UVARSI_DIR": str(tmp_path),
        "UVARSI_APP_DIR": str(ROOT / "app"),
        "UVARSI_DB": str(database),
        "UVARSI_ENV_FILE": str(env_file),
        "UVARSI_HEALTH_PY": sys.executable,
    }
    result = subprocess.run(
        [shutil.which("bash"), str(ROOT / "hetzner/uvarsi-deploy-state.sh"), "run-day-change"],
        env=env, capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert not (tmp_path / ".zmena_dna_state").exists()

def test_real_wrapper_publishes_prepared_offers_and_receipt(tmp_path):
    """Celý vstup run-day-change: wrapper, podprocesy, staging aj skutočný bloček."""
    from app.ingredient_catalog import load_ingredient_catalog
    from app.plan_calendar import bratislava_day
    from tests.test_recipe_mode_matrix import MATCHABLE_PRODUCT_NAMES, VERIFIED_WEEKLY_OFFERS

    day = bratislava_day()
    end = day + datetime.timedelta(days=6)
    live = tmp_path / "live"
    live.mkdir()
    database = live / "uvarsi.db"
    ingredients = load_ingredient_catalog()
    fixtures = {}
    old_db = collector.DB
    collector.DB = str(database)
    try:
        con = collector.db()
        try:
            for store in ("kaufland", "tesco", "lidl"):
                prepared, _ = leaflet(store, day, end)
                offers = []
                candidates = [
                    row for row in VERIFIED_WEEKLY_OFFERS
                    if row[1] == store.capitalize()
                ]
                for index in range(1, 21):
                    ingredient_id, _, package, sale, ordinary = candidates[(index - 1) % len(candidates)]
                    ingredient = ingredients.by_id(ingredient_id)
                    offer = valid_offer(store, index)
                    name = MATCHABLE_PRODUCT_NAMES.get(ingredient_id, ingredient.name)
                    offer.update({
                        "nazov": name if index <= len(candidates) else f"{name} {index}",
                        "kategoria": ingredient.category,
                        "jednotka": package,
                        "cena": float(sale),
                        "povodna": float(ordinary),
                        "zlava": None,
                        "valid_from": day.isoformat(),
                        "valid_to": end.isoformat(),
                    })
                    offers.append(offer)
                fixtures[store] = {
                    "pages": prepared.pages,
                    "manifest": prepared.manifest,
                    "offers": offers,
                }
                if store != "kaufland":
                    World.cache(None, con, store, prepared, offers)
        finally:
            con.close()
    finally:
        collector.DB = old_db

    fixture_path = tmp_path / "fixtures.json"
    fixture_path.write_text(json.dumps(fixtures))
    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(
        """
import json, os, socket, sys
def blocked(*args, **kwargs):
    raise RuntimeError("network disabled in test")
socket.socket.connect = blocked
sys.path.insert(0, os.environ["TEST_APP"])
import zbierac_akcii as z
data = json.load(open(os.environ["TEST_FIXTURES"]))
def prepare(store, today=None):
    item = data[store]
    manifest = item["manifest"]
    return z.PreparedCollection(
        pages=[tuple(p) for p in item["pages"]],
        manifest=manifest,
        page_manifest={p["source_page"]: p for p in manifest["pages"]},
        provenance=z.provenance_from_manifest(manifest),
    )
z.prepare_store_collection = prepare
z.official_kaufland_offers = lambda today=None: data["kaufland"]["offers"]
def no_paid(*args, **kwargs):
    raise RuntimeError("paid reading disabled in test")
z.zbieraj = no_paid
z.load_key = no_paid
"""
    )
    env_file = live / "uvarsi.env"
    env_file.write_text("PLATBY_ZAPNUTE=0\nUVARSI_PAYMENTS_ENABLED=0\n")
    index = live / "index.html"
    shutil.copy2(ROOT / "index.html", index)
    landing = live / "landing.json"
    receipt = tmp_path / "refresh_test.py"
    receipt.write_text(chr(10).join([
        "import os, sys",
        "from pathlib import Path",
        f"sys.path.insert(0, {str(ROOT)!r})",
        "from hetzner import refresh_blocek",
        "refresh_blocek.LANDING_DATA_PATH = Path(os.environ['UVARSI_LANDING_DATA'])",
        "refresh_blocek.main()",
    ]))
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("UVARSI_") and key != "ANTHROPIC_API_KEY"
    }
    env.update({
        "TZ": "UTC",
        "UVARSI_DIR": str(live),
        "UVARSI_APP_DIR": str(ROOT / "app"),
        "UVARSI_DB": str(database),
        "UVARSI_ENV_FILE": str(env_file),
        "UVARSI_HEALTH_PY": sys.executable,
        "UVARSI_LANDING_DATA": str(landing),
        "UVARSI_PUBLIC_INDEX": str(index),
        "UVARSI_RECEIPT_REFRESH": str(receipt),
        "UVARSI_DEPLOY_STATE_SCRIPT": str(ROOT / "hetzner/uvarsi-deploy-state.sh"),
        "PYTHONPATH": str(hook),
        "TEST_APP": str(ROOT / "app"),
        "TEST_FIXTURES": str(fixture_path),
    })
    result = subprocess.run(
        ["bash", str(ROOT / "hetzner/uvarsi-deploy-state.sh"), "run-day-change"],
        env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    import sqlite3
    with sqlite3.connect(database) as con:
        counts = dict(con.execute("SELECT obchod, COUNT(*) FROM akcie GROUP BY obchod"))
    assert counts == {"Kaufland": 20, "Tesco": 20, "Lidl": 20}, result.stdout + result.stderr
    assert landing.is_file(), result.stdout + result.stderr
    state = json.loads((live / ".zmena_dna_state").read_text())
    assert state["complete"] is True, result.stdout + result.stderr
    assert state["fallback_attempts"] == 0
