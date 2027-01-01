"""Kaufland: sviatočná medzera medzi letákmi (1. 1. 2027)."""
import datetime
import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import zbierac_akcii as collector  # noqa: E402


def _html(date_from, date_to, count=30):
    offers = [
        {
            "offerId": f"gap-{i}",
            "dateFrom": date_from,
            "dateTo": date_to,
            "title": f"Maslo čerstvé {i}",
            "unit": "250 g",
            "price": 1.49,
            "discount": 25,
            "formattedOldPrice": "1,99",
        }
        for i in range(count)
    ]
    payload = {
        "component": "OfferTemplate",
        "props": {"offerData": {"cycles": [{"categories": [
            {"displayName": "Trvanlivé potraviny", "offers": offers},
        ]}]}},
    }
    return (
        "<html><script>window.SSR = window.SSR || {}; "
        "window.SSR['fixture'] = " + json.dumps(payload, ensure_ascii=False)
        + ";</script></html>"
    )


def _serve(monkeypatch, html):
    monkeypatch.setattr(
        collector.requests,
        "get",
        lambda *a, **k: types.SimpleNamespace(
            status_code=200, text=html,
            headers={"content-type": "text/html; charset=UTF-8"},
        ),
    )


def test_explicit_zero_keeps_old_today_only_behaviour(monkeypatch):
    _serve(monkeypatch, _html("2027-01-02", "2027-01-06"))
    with pytest.raises(ValueError, match="dnešné potravinové ponuky"):
        collector.official_kaufland_offers(
            today=datetime.date(2027, 1, 1), upcoming_within_days=0
        )


def test_gap_day_prepares_next_leaflet_with_original_validity(monkeypatch):
    _serve(monkeypatch, _html("2027-01-02", "2027-01-06"))
    offers = collector.official_kaufland_offers(today=datetime.date(2027, 1, 1))
    assert len(offers) == 30
    assert {(o["valid_from"], o["valid_to"]) for o in offers} == {
        ("2027-01-02", "2027-01-06")
    }


def test_current_leaflet_wins_over_upcoming(monkeypatch):
    _serve(monkeypatch, _html("2026-12-27", "2026-12-31"))
    offers = collector.official_kaufland_offers(
        today=datetime.date(2026, 12, 28),
        upcoming_within_days=collector.KAUFLAND_UPCOMING_PRESTAGE_DAYS,
    )
    assert {(o["valid_from"], o["valid_to"]) for o in offers} == {
        ("2026-12-27", "2026-12-31")
    }


def test_leaflet_further_than_window_is_not_prepared(monkeypatch):
    _serve(monkeypatch, _html("2027-01-07", "2027-01-13"))
    with pytest.raises(ValueError, match="dnešné potravinové ponuky"):
        collector.official_kaufland_offers(
            today=datetime.date(2027, 1, 1),
            upcoming_within_days=collector.KAUFLAND_UPCOMING_PRESTAGE_DAYS,
        )


def _upcoming_offers(count=20):
    offers = []
    for index in range(1, count + 1):
        offers.append({
            "obchod": "Kaufland",
            "nazov": f"Maslo čerstvé {index}",
            "kategoria": "mliecne",
            "cena": 1.49,
            "povodna": 1.99,
            "zlava": "-25 %",
            "jednotka": "ks",
            "source_url": collector.KAUFLAND_OFFERS_URL,
            "source_page": 1,
            "valid_from": "2027-01-02",
            "valid_to": "2027-01-06",
        })
    return offers


def test_failed_official_refresh_keeps_upcoming_stage_and_skips_paid_fallback(
    monkeypatch, tmp_path
):
    database = tmp_path / "uvarsi.db"
    monkeypatch.setattr(collector, "DB", str(database))
    monkeypatch.setattr(collector, "monday", lambda: "2026-12-28")
    monkeypatch.setattr(collector, "business_day", lambda: datetime.date(2027, 1, 1))
    monkeypatch.setattr(collector.source_policy, "approved_source", lambda *_args: True)
    offers = _upcoming_offers()
    con = collector.db()
    collector.stage_store_collection(con, "2026-12-28", "Kaufland", offers)
    collector.record_stage_failure(
        con, "2026-12-28", "Kaufland", "neskorší neúspešný pokus", structural=False
    )
    con.close()
    monkeypatch.setattr(
        collector,
        "official_kaufland_offers",
        lambda today=None: (_ for _ in ()).throw(ValueError("zdroj dočasne nedostupný")),
    )
    monkeypatch.setattr(
        collector,
        "prepare_store_collection",
        lambda *_args, **_kwargs: pytest.fail(
            "pripravený budúci leták nesmie spustiť platený fallback"
        ),
    )
    monkeypatch.setattr(
        collector,
        "load_key",
        lambda: pytest.fail("pripravený budúci leták nesmie načítať AI kľúč"),
    )

    collector.main(["kaufland"])

    con = collector.db()
    names = [row[0] for row in con.execute(
        "SELECT nazov FROM akcie_staging WHERE obchod='Kaufland'"
    )]
    status = con.execute(
        "SELECT stav, failure_kind, valid_from, valid_to FROM zber_staging_stav "
        "WHERE obchod='Kaufland'"
    ).fetchone()
    active = con.execute("SELECT COUNT(*) FROM akcie WHERE obchod='Kaufland'").fetchone()[0]
    con.close()
    assert len(names) == 20
    assert tuple(status) == ("ok", None, "2027-01-02", "2027-01-06")
    assert active == 0


def test_gap_day_collection_stages_upcoming_leaflet_without_publishing(
    monkeypatch, tmp_path
):
    database = tmp_path / "uvarsi.db"
    monkeypatch.setattr(collector, "DB", str(database))
    monkeypatch.setattr(collector, "monday", lambda: "2026-12-28")
    monkeypatch.setattr(collector, "business_day", lambda: datetime.date(2027, 1, 1))
    monkeypatch.setattr(collector.source_policy, "approved_source", lambda *_args: True)
    offers = _upcoming_offers()
    monkeypatch.setattr(collector, "official_kaufland_offers", lambda today=None: offers)
    monkeypatch.setattr(
        collector,
        "prepare_store_collection",
        lambda *_args, **_kwargs: pytest.fail("oficiálny budúci leták stačí bez fallbacku"),
    )

    collector.main(["kaufland"])

    con = collector.db()
    staged = con.execute(
        "SELECT COUNT(*), MIN(valid_from), MAX(valid_to) FROM akcie_staging "
        "WHERE obchod='Kaufland'"
    ).fetchone()
    active = con.execute("SELECT COUNT(*) FROM akcie").fetchone()[0]
    con.close()
    assert tuple(staged) == (20, "2027-01-02", "2027-01-06")
    assert active == 0
    assert collector.staged_upcoming_store_ready(
        collector.db(), "2026-12-28", "Kaufland", today=datetime.date(2027, 1, 1)
    )
