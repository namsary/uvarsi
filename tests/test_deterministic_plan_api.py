"""HTTP contract for the synchronous deterministic recipe-engine rollout."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
import json
import sys
import threading
import time
import types

import pytest

from app.deterministic_plan import NoCompatiblePlan, build_deterministic_plan
from app.ingredient_catalog import load_ingredient_catalog
from app.weekly_data import current_monday
from tests.test_recipe_mode_matrix import VERIFIED_WEEKLY_OFFERS
from tests.test_server import (
    grant_premium,
    insert_hashed_session,
    load_server,
    plan_client,
)


@pytest.fixture(autouse=True)
def _clear_recipe_engine_flag_cache():
    yield
    module = sys.modules.get("config")
    if module is not None and hasattr(module, "recipe_engine_mode"):
        module.recipe_engine_mode.cache_clear()


def _realistic_offer_rows(store_override=None):
    ingredients = load_ingredient_catalog()
    today = date.today()
    week = current_monday(today)
    valid_to = today + timedelta(days=6)
    rows = []
    for page, (ingredient_id, store, package, sale, ordinary) in enumerate(
        VERIFIED_WEEKLY_OFFERS, start=1
    ):
        store = store_override or store
        ingredient = ingredients.by_id(ingredient_id)
        discount = round((1 - Decimal(sale) / Decimal(ordinary)) * 100)
        rows.append(
            (
                week,
                ingredient.name,
                store,
                float(sale),
                float(ordinary),
                f"-{discount} %",
                package,
                ingredient.category,
                f"https://fixtures.uvar.si/{store.casefold()}/{page}",
                page,
                today.isoformat(),
                valid_to.isoformat(),
            )
        )
    return rows


def _bomb_model_modules(monkeypatch):
    class ForbiddenClient:
        def __init__(self, *args, **kwargs):
            raise AssertionError("synchronous deterministic API constructed a model client")

    poison = types.SimpleNamespace(
        Anthropic=ForbiddenClient,
        AsyncAnthropic=ForbiddenClient,
        OpenAI=ForbiddenClient,
        AsyncOpenAI=ForbiddenClient,
        Client=ForbiddenClient,
    )
    monkeypatch.setitem(sys.modules, "anthropic", poison)
    monkeypatch.setitem(sys.modules, "openai", poison)


def _server(
    monkeypatch, tmp_path, *, mode="on", premium=True, pantry=(), diet="standard",
    offer_count=None, offer_store=None,
):
    monkeypatch.setenv("UVARSI_RECIPE_ENGINE", mode)
    offer_rows = _realistic_offer_rows(store_override=offer_store)
    if offer_count is not None:
        offer_rows = offer_rows[:offer_count]
    server = load_server(monkeypatch, tmp_path, offer_rows)
    server.recipe_engine_mode.cache_clear()
    represented_stores = ",".join(sorted({row[2] for row in offer_rows}))
    with server.db() as con:
        con.execute(
            """INSERT INTO pouzivatelia
               (id,email,osoby,dospeli,deti,frekvencia,obchody,stravovanie)
               VALUES (1,'plan@uvar.si',4,2,2,2,?,?)""",
            (represented_stores, diet),
        )
        insert_hashed_session(server, con, "session-1", 1)
        for name, amount, unit in pantry:
            con.execute(
                "INSERT INTO spajza (user_id,nazov,mnozstvo,jednotka) VALUES (1,?,?,?)",
                (name, amount, unit),
            )
        con.commit()
    if premium:
        grant_premium(server, 1)
    _bomb_model_modules(monkeypatch)
    return server


def _counts(server):
    with server.db() as con:
        return {
            "jobs": con.execute("SELECT COUNT(*) FROM plan_jobs").fetchone()[0],
            "costs": con.execute("SELECT COUNT(*) FROM naklady").fetchone()[0],
            "shared": con.execute("SELECT COUNT(*) FROM plany_zdielane").fetchone()[0],
            "personal": con.execute("SELECT COUNT(*) FROM plany").fetchone()[0],
        }


@pytest.mark.parametrize("mode", ("off", "shadow"))
def test_off_and_shadow_keep_the_deterministic_no_queue_contract(monkeypatch, tmp_path, mode):
    server = _server(monkeypatch, tmp_path, mode=mode)

    response = plan_client(server, 1, wait_for_worker=False).post("/api/plan/generuj")

    assert response.status_code == 200
    assert response.json()["meta"]["engine"] == "deterministic"
    counts = _counts(server)
    assert counts["jobs"] == counts["costs"] == 0
    assert counts["personal"] == 1


def test_on_returns_a_ready_regular_plan_without_jobs_or_model_costs(monkeypatch, tmp_path):
    server = _server(monkeypatch, tmp_path)
    before = _counts(server)

    response = plan_client(server, 1, wait_for_worker=False).post("/api/plan/generuj")

    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["engine"] == "deterministic"
    assert payload["meta"]["mode"] == "standard"
    start = server.plan_start_day(payload["tyzden"], server.bratislava_day())
    assert payload["jedla"][0]["den"] == start
    assert sum(meal["pokryva_dni"] for meal in payload["jedla"]) == (
        7 - server.DAY_ORDER.index(start)
    )
    after = _counts(server)
    assert after["jobs"] == before["jobs"] == 0
    assert after["costs"] == before["costs"] == 0
    assert after["shared"] == after["personal"] == 1


def test_last_two_weeks_change_personal_selection_without_poisoning_shared_cache(
    monkeypatch, tmp_path
):
    server = _server(monkeypatch, tmp_path)
    week = date.fromisoformat(server.monday())
    with server.db() as con:
        for age, recipe_id in ((1, "classic_lecho_egg"), (2, "classic_roast_pork_root_veg"), (3, "older_recipe")):
            con.execute(
                "INSERT INTO plany (user_id,tyzden,json) VALUES (?,?,?)",
                (
                    1,
                    (week - timedelta(weeks=age)).isoformat(),
                    json.dumps({"jedla": [{"recept": {"template_id": recipe_id}}]}),
                ),
            )
        con.commit()
    captured = []
    real_builder = server.build_deterministic_plan

    def recording_builder(**kwargs):
        captured.append(kwargs)
        return real_builder(**kwargs)

    monkeypatch.setattr(server, "build_deterministic_plan", recording_builder)
    client = plan_client(server, 1, wait_for_worker=False)

    response = client.post("/api/plan/generuj")

    assert response.status_code == 200
    assert len(captured) == 1
    assert set(captured[0]["recent_template_ids"]) == {
        "classic_lecho_egg", "classic_roast_pork_root_veg"
    }
    assert _counts(server)["shared"] == 0
    assert client.get("/api/plan").status_code == 200


def test_algorithm_upgrade_rebuilds_an_existing_plan_without_using_todays_quota(
    monkeypatch, tmp_path
):
    server = _server(monkeypatch, tmp_path, premium=False, offer_store="Lidl")
    client = plan_client(server, 1, wait_for_worker=False)
    assert client.post("/api/plan/generuj").status_code == 200

    with server.db() as con:
        row = con.execute(
            "SELECT json FROM plany WHERE user_id=1 AND tyzden=?",
            (server.monday(),),
        ).fetchone()
        plan = json.loads(row["json"])
        plan[server.PLAN_META_KEY]["algo_version"] = server.PLAN_ALGO_VERSION - 1
        con.execute(
            "UPDATE plany SET json=? WHERE user_id=1 AND tyzden=?",
            (json.dumps(plan, ensure_ascii=False), server.monday()),
        )
        con.execute(
            "INSERT INTO plany (user_id,tyzden,json) VALUES (?,?,?)",
            (
                1,
                (date.fromisoformat(server.monday()) - timedelta(weeks=1)).isoformat(),
                json.dumps({"jedla": [{"recept": {"template_id": "classic_lecho_egg"}}]}),
            ),
        )
        con.commit()

    stale = client.get("/api/plan")
    assert stale.status_code == 200
    assert stale.json()["vyzaduje_akciu"] is True
    with server.db() as con:
        assert con.execute(
            "SELECT COUNT(*) FROM plany WHERE user_id=1 AND tyzden=?",
            (server.monday(),),
        ).fetchone()[0] == 1

    rebuilt = client.post("/api/plan/generuj")
    assert rebuilt.status_code == 200, rebuilt.text
    assert client.post("/api/plan/generuj?force=1").status_code == 429
    with server.db() as con:
        assert con.execute("SELECT SUM(pocet) FROM prepocty").fetchone()[0] == 1
        saved = json.loads(con.execute(
            "SELECT json FROM plany WHERE user_id=1 AND tyzden=?",
            (server.monday(),),
        ).fetchone()["json"])
    assert saved[server.PLAN_META_KEY]["algo_version"] == server.PLAN_ALGO_VERSION


def test_on_uses_exact_seed_and_known_pantry_without_sharing_pantry_plan(
    monkeypatch, tmp_path
):
    server = _server(
        monkeypatch,
        tmp_path,
        pantry=(("ryža", 950, "g"), ("tofu", 400, "g"), ("cícer", 500, "g")),
    )
    captured = []

    def recording_builder(**kwargs):
        captured.append(kwargs)
        return build_deterministic_plan(**kwargs)

    monkeypatch.setattr(server, "build_deterministic_plan", recording_builder)

    client = plan_client(server, 1, wait_for_worker=False)
    response = client.post("/api/plan/zo-spajze")

    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["engine"] == "deterministic"
    assert captured[0]["pantry_driven"] is True
    with server.db() as con:
        user = con.execute("SELECT * FROM pouzivatelia WHERE id=1").fetchone()
        raw_pantry = server.spajza_pouzivatela(con, 1, True)
    signature = server.podpis_planu(
        server.monday(), ["Lidl", "Kaufland", "Tesco"], 2,
        server.akcie_pre(["Lidl", "Kaufland", "Tesco"]), raw_pantry,
        adults=2, children=2, zo_spajze=True,
        stravovanie=server.efektivne_stravovanie(user, True),
    )
    assert captured[0]["seed"] == f"{server.monday()}:{signature}:1"
    pantry_by_id = {item.ingredient_id: item for item in captured[0]["pantry"]}
    assert pantry_by_id["rice"].quantity.amount == Decimal("950")
    assert pantry_by_id["tofu"].quantity.amount == Decimal("400")
    counts = _counts(server)
    assert counts["jobs"] == counts["costs"] == counts["shared"] == 0
    assert counts["personal"] == 1
    assert client.get("/api/plan").json()["nakupny_zoznam"] == payload["nakupny_zoznam"]


@pytest.mark.parametrize(
    ("premium", "stored", "effective"),
    ((False, "vegan", "standard"), (True, "vegan", "vegan")),
)
def test_on_uses_only_the_server_authorized_diet_mode(
    monkeypatch, tmp_path, premium, stored, effective
):
    server = _server(
        monkeypatch, tmp_path, premium=premium, diet=stored,
        offer_store="Lidl",
    )

    response = plan_client(server, 1, wait_for_worker=False).post("/api/plan/generuj")

    assert response.status_code == 200, response.text
    assert response.json()["meta"]["mode"] == effective


def test_on_cache_hit_does_not_consume_another_generation(monkeypatch, tmp_path):
    server = _server(monkeypatch, tmp_path)
    client = plan_client(server, 1, wait_for_worker=False)

    first = client.post("/api/plan/generuj")
    second = client.post("/api/plan/generuj")

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    with server.db() as con:
        assert con.execute("SELECT SUM(pocet) FROM prepocty").fetchone()[0] == 1
    assert _counts(server)["jobs"] == _counts(server)["costs"] == 0


def test_concurrent_identical_regular_requests_share_one_build_and_one_quota(
    monkeypatch, tmp_path
):
    server = _server(monkeypatch, tmp_path)
    original_builder = server.build_deterministic_plan
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def slow_builder(**kwargs):
        calls.append(kwargs)
        entered.set()
        assert release.wait(5), "test did not release the deterministic builder"
        return original_builder(**kwargs)

    monkeypatch.setattr(server, "build_deterministic_plan", slow_builder)
    start = threading.Barrier(2)

    def request_plan():
        client = plan_client(server, 1, wait_for_worker=False)
        start.wait(timeout=5)
        return client.post("/api/plan/generuj")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(request_plan)
        second = pool.submit(request_plan)
        assert entered.wait(5), "neither request reached the deterministic builder"
        time.sleep(0.15)
        release.set()
        responses = (first.result(timeout=10), second.result(timeout=10))

    assert [response.status_code for response in responses] == [200, 200]
    assert responses[0].json() == responses[1].json()
    assert len(calls) == 1
    with server.db() as con:
        assert con.execute("SELECT SUM(pocet) FROM prepocty").fetchone()[0] == 1


def test_concurrent_identical_failed_requests_share_the_same_failure(
    monkeypatch, tmp_path
):
    server = _server(monkeypatch, tmp_path)
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def failing_builder(**kwargs):
        calls.append(kwargs)
        entered.set()
        assert release.wait(5), "test did not release the deterministic builder"
        raise NoCompatiblePlan("diet_too_strict", ("use_standard_mode",))

    monkeypatch.setattr(server, "build_deterministic_plan", failing_builder)
    client = plan_client(server, 1, wait_for_worker=False)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.post, "/api/plan/generuj")
        second = pool.submit(client.post, "/api/plan/generuj")
        assert entered.wait(5), "neither request reached the deterministic builder"
        time.sleep(0.15)
        release.set()
        responses = (first.result(timeout=10), second.result(timeout=10))

    assert [response.status_code for response in responses] == [422, 422]
    assert responses[0].json() == responses[1].json()
    assert len(calls) == 1
    with server.db() as con:
        assert con.execute("SELECT COALESCE(SUM(pocet),0) FROM prepocty").fetchone()[0] == 0


def test_concurrent_force_requests_from_the_same_plan_share_one_regeneration(
    monkeypatch, tmp_path
):
    server = _server(monkeypatch, tmp_path)
    client = plan_client(server, 1, wait_for_worker=False)
    assert client.post("/api/plan/generuj").status_code == 200

    original_builder = server.build_deterministic_plan
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def slow_builder(**kwargs):
        calls.append(kwargs)
        entered.set()
        assert release.wait(5), "test did not release the deterministic builder"
        return original_builder(**kwargs)

    monkeypatch.setattr(server, "build_deterministic_plan", slow_builder)
    start = threading.Barrier(2)

    def regenerate():
        request_client = plan_client(server, 1, wait_for_worker=False)
        start.wait(timeout=5)
        return request_client.post("/api/plan/generuj?force=1")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(regenerate)
        second = pool.submit(regenerate)
        assert entered.wait(5), "neither request reached the deterministic builder"
        time.sleep(0.15)
        release.set()
        responses = (first.result(timeout=10), second.result(timeout=10))

    assert [response.status_code for response in responses] == [200, 200]
    assert responses[0].json() == responses[1].json()
    assert len(calls) == 1
    with server.db() as con:
        assert con.execute("SELECT SUM(pocet) FROM prepocty").fetchone()[0] == 2


def test_concurrent_identical_pantry_requests_share_one_build_and_one_quota(
    monkeypatch, tmp_path
):
    server = _server(
        monkeypatch,
        tmp_path,
        pantry=(("ryža", 950, "g"), ("tofu", 400, "g"), ("cícer", 500, "g")),
    )
    original_builder = server.build_deterministic_plan
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def slow_builder(**kwargs):
        calls.append(kwargs)
        entered.set()
        assert release.wait(5), "test did not release the deterministic builder"
        return original_builder(**kwargs)

    monkeypatch.setattr(server, "build_deterministic_plan", slow_builder)
    start = threading.Barrier(2)

    def request_pantry_plan():
        client = plan_client(server, 1, wait_for_worker=False)
        start.wait(timeout=5)
        return client.post("/api/plan/zo-spajze")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(request_pantry_plan)
        second = pool.submit(request_pantry_plan)
        assert entered.wait(5), "neither request reached the deterministic builder"
        time.sleep(0.15)
        release.set()
        responses = (first.result(timeout=10), second.result(timeout=10))

    assert [response.status_code for response in responses] == [200, 200]
    assert responses[0].json() == responses[1].json()
    assert len(calls) == 1
    with server.db() as con:
        assert con.execute("SELECT SUM(pocet) FROM prepocty").fetchone()[0] == 1


def test_on_maps_exactly_fourteen_offers_to_an_actionable_typed_error(
    monkeypatch, tmp_path
):
    server = _server(monkeypatch, tmp_path, offer_count=14)

    response = plan_client(server, 1, wait_for_worker=False).post("/api/plan/generuj")

    assert response.status_code == 503
    payload = response.json()
    assert payload["kod"] == "insufficient_offers"
    assert [item["kod"] for item in payload["navrhy"]] == [
        "add_store",
        "wait_for_complete_flyer_refresh",
    ]
    assert all(item["text"] for item in payload["navrhy"])
    counts = _counts(server)
    assert counts["jobs"] == counts["costs"] == 0
    with server.db() as con:
        assert con.execute("SELECT COALESCE(SUM(pocet),0) FROM prepocty").fetchone()[0] == 0


def test_identical_pantry_request_reuses_personal_cache_without_quota_or_cost(
    monkeypatch, tmp_path
):
    server = _server(
        monkeypatch,
        tmp_path,
        pantry=(("ryža", 950, "g"), ("tofu", 400, "g"), ("cícer", 500, "g")),
    )
    client = plan_client(server, 1, wait_for_worker=False)

    first = client.post("/api/plan/zo-spajze")
    second = client.post("/api/plan/zo-spajze")

    assert first.status_code == second.status_code == 200
    assert second.json() == first.json()
    counts = _counts(server)
    assert counts["personal"] == 1
    assert counts["jobs"] == counts["costs"] == 0
    with server.db() as con:
        assert con.execute("SELECT COALESCE(SUM(pocet),0) FROM prepocty").fetchone()[0] == 1


def test_regular_selection_ignores_pantry_but_personal_shopping_uses_it(
    monkeypatch, tmp_path
):
    pantry = (("ryža", 950, "g"), ("tofu", 400, "g"), ("cícer", 500, "g"))
    with_pantry = _server(monkeypatch, tmp_path, pantry=pantry)
    response = plan_client(with_pantry, 1, wait_for_worker=False).post("/api/plan/generuj")
    assert response.status_code == 200
    personal = response.json()

    with with_pantry.db() as con:
        shared = json.loads(con.execute("SELECT json FROM plany_zdielane").fetchone()[0])

    assert [meal["recept"]["template_id"] for meal in personal["jedla"]] == [
        meal["recept"]["template_id"] for meal in shared["jedla"]
    ]
    for personal_meal, shared_meal in zip(personal["jedla"], shared["jedla"]):
        assert personal_meal["recept"]["skontroluj_doma"] == (
            shared_meal["recept"]["skontroluj_doma"]
        )
        assert all("spajza" not in item for item in personal_meal["suroviny"])
        assert all("spajza" not in item for item in shared_meal["suroviny"])
        assert not any(
            dose.endswith(" zo špajze")
            for dose in personal_meal["recept"]["davky"]
        )
        assert not any(
            dose.endswith(" zo špajze")
            for dose in shared_meal["recept"]["davky"]
        )
    assert personal["nakupny_zoznam"] != shared["nakupny_zoznam"]


def test_regular_plan_reports_the_pantry_snapshot_from_generation_time(
    monkeypatch, tmp_path
):
    server = _server(monkeypatch, tmp_path, pantry=(("ryža", 500, "g"),))
    client = plan_client(server, 1, wait_for_worker=False)

    created = client.post("/api/plan/generuj")
    assert created.status_code == 200
    assert created.json()["spajza"] == [
        {"nazov": "ryža", "mnozstvo": 500.0, "jednotka": "g"}
    ]

    with server.db() as con:
        con.execute(
            "UPDATE spajza SET mnozstvo=250 WHERE user_id=1 AND nazov='ryža'"
        )
        con.commit()

    reread = client.get("/api/plan")
    assert reread.status_code == 200
    assert reread.json()["spajza"] == created.json()["spajza"]
    assert client.get("/api/me").json()["spajza"] == [
        {"nazov": "ryža", "mnozstvo": 250.0, "jednotka": "g"}
    ]


def test_force_uses_the_next_bounded_variant_and_still_respects_daily_limit(
    monkeypatch, tmp_path
):
    server = _server(monkeypatch, tmp_path, premium=True)
    client = plan_client(server, 1, wait_for_worker=False)

    first = client.post("/api/plan/generuj")
    second = client.post("/api/plan/generuj?force=1")

    assert first.status_code == second.status_code == 200
    assert [meal["recept"]["template_id"] for meal in first.json()["jedla"]] != [
        meal["recept"]["template_id"] for meal in second.json()["jedla"]
    ]
    for _ in range(server.LIMIT_PREPOCTOV_PREMIUM - 2):
        assert client.post("/api/plan/generuj?force=1").status_code == 200
    refused = client.post("/api/plan/generuj?force=1")
    assert refused.status_code == 429
    assert refused.json()["kod"] == server.KOD_LIMIT_PREPOCTOV
    assert _counts(server)["jobs"] == _counts(server)["costs"] == 0


@pytest.mark.parametrize(
    ("code", "status", "suggestions"),
    (
        ("insufficient_offers", 503, ["add_store", "wait_for_complete_flyer_refresh"]),
        ("diet_too_strict", 422, ["add_store", "use_standard_mode"]),
        ("unmeasurable_packages", 503, ["wait_for_complete_flyer_refresh"]),
    ),
)
def test_typed_no_plan_errors_are_actionable_and_do_not_burn_the_limit(
    monkeypatch, tmp_path, code, status, suggestions
):
    server = _server(monkeypatch, tmp_path)

    def fail(**_kwargs):
        raise NoCompatiblePlan(code, suggestions)

    monkeypatch.setattr(server, "build_deterministic_plan", fail)
    response = plan_client(server, 1, wait_for_worker=False).post("/api/plan/generuj")

    assert response.status_code == status
    payload = response.json()
    assert payload["kod"] == code
    assert [item["kod"] for item in payload["navrhy"]] == suggestions
    assert all(item["text"] for item in payload["navrhy"])
    assert _counts(server)["jobs"] == _counts(server)["costs"] == 0
    with server.db() as con:
        assert con.execute("SELECT COALESCE(SUM(pocet),0) FROM prepocty").fetchone()[0] == 0


def test_cache_write_is_atomic_when_shared_storage_fails(monkeypatch, tmp_path):
    server = _server(monkeypatch, tmp_path)

    def fail_shared(*_args, **_kwargs):
        raise RuntimeError("controlled storage failure")

    monkeypatch.setattr(server, "uloz_zdielany_plan", fail_shared)
    response = plan_client(server, 1, wait_for_worker=False).post("/api/plan/generuj")

    assert response.status_code == 500
    assert "controlled storage failure" not in response.text
    counts = _counts(server)
    assert counts["shared"] == counts["personal"] == 0
    with server.db() as con:
        assert con.execute("SELECT COALESCE(SUM(pocet),0) FROM prepocty").fetchone()[0] == 0


def test_shared_plan_from_an_earlier_day_is_not_reused(monkeypatch, tmp_path):
    """Pondelkový zdieľaný plán sa v piatok neprevezme: nakúpilo by sa aj
    na dni, ktoré už prešli. Plán začínajúci dneškom sa prevziať smie."""
    import datetime

    server = load_server(monkeypatch, tmp_path, [])
    friday = datetime.date(2026, 12, 11)
    monday_plan = {"tyzden": "2026-12-07", "jedla": [{"den": "PO"}, {"den": "ST"}]}
    friday_plan = {"tyzden": "2026-12-07", "jedla": [{"den": "PI"}, {"den": "NE"}]}
    next_week = {"tyzden": "2026-12-14", "jedla": [{"den": "PO"}]}

    assert server._shared_plan_starts_today(monday_plan, friday) is False
    assert server._shared_plan_starts_today(friday_plan, friday) is True
    assert server._shared_plan_starts_today(next_week, friday) is True
