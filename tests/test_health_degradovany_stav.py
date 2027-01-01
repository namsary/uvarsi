"""/api/health nesmie hlásiť zdravý stav, keď systém nie je v poriadku.

Regresia: odpoveď bola vždy 200 bez jediného súhrnného poľa, takže mŕtvy
plánovací worker alebo prázdny týždeň vyzerali ako "všetko v poriadku".
Stavový kód ostáva 200 zámerne: samopull.sh, recipe-engine-rollout.sh
a payment-smoke.py berú nie-200 ako zlyhanie nasadenia. Súhrn je v poli `stav`.
"""
import importlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]

ZIVA_FRONTA = {
    "queued": 0, "oldest_seconds": None, "worker_alive": True,
    "heartbeat_seconds": 3, "heartbeat_at": None, "last_ready": None,
    "failed": 0, "blocking_code": None,
}
PONUKA = {"obchod": "Kaufland"}
VSETKY_OBCHODY = [{"obchod": obchod} for obchod in ("Kaufland", "Tesco", "Lidl")]


@pytest.fixture
def server(monkeypatch, tmp_path):
    monkeypatch.setenv("UVARSI_DB", str(tmp_path / "health.db"))
    monkeypatch.setenv("UVARSI_URL", "https://uvar.si")
    monkeypatch.setenv("UVARSI_VERSION_FILE", str(ROOT / "VERSION"))
    monkeypatch.setenv("UVARSI_STATIC", str(tmp_path / "static"))
    monkeypatch.setenv("UVARSI_SUPERVISOR_SUCCESS_STATE", str(tmp_path / "ok"))
    monkeypatch.syspath_prepend(str(ROOT / "app"))
    sys.modules.pop("server", None)
    module = importlib.import_module("server")
    yield module
    sys.modules.pop("server", None)


def _health(server, monkeypatch, *, fronta, ponuky):
    monkeypatch.setattr(server.plan_jobs, "health", lambda con, now: dict(fronta))
    monkeypatch.setattr(server, "offers_for_current_week", lambda con, st, d: list(ponuky))
    response = TestClient(server.app).get("/api/health")
    assert response.status_code == 200
    return response.json()


def test_health_je_ok_ked_worker_zije_a_su_data(server, monkeypatch):
    data = _health(server, monkeypatch, fronta=ZIVA_FRONTA, ponuky=VSETKY_OBCHODY)
    assert data["stav"] == "ok"
    assert data["problemy"] == []


def test_health_nehlasi_ok_ked_jeden_obchod_nema_akcie(server, monkeypatch):
    # Incident 14. 10.: Tesco malo 0 akcií a health hlásil "ok".
    data = _health(server, monkeypatch, fronta=ZIVA_FRONTA, ponuky=[PONUKA])
    assert data["stav"] == "degradovane"
    assert "chyba_obchod" in data["problemy"]


def test_health_nehlasi_ok_ked_worker_nebezi(server, monkeypatch):
    fronta = {**ZIVA_FRONTA, "worker_alive": False, "heartbeat_seconds": None,
              "blocking_code": "worker_heartbeat_stale"}
    data = _health(server, monkeypatch, fronta=fronta, ponuky=[PONUKA])
    assert data["stav"] == "degradovane"
    assert "worker_nebezi" in data["problemy"]
    assert data["plan_queue"]["worker_alive"] is False


def test_health_nehlasi_ok_ked_fronta_je_zaseknuta(server, monkeypatch):
    fronta = {**ZIVA_FRONTA, "blocking_code": "queue_oldest_exceeded"}
    data = _health(server, monkeypatch, fronta=fronta, ponuky=[PONUKA])
    assert data["stav"] == "degradovane"
    assert "fronta_zaseknuta" in data["problemy"]


def test_health_nehlasi_ok_ked_chybaju_data_tyzdna(server, monkeypatch):
    data = _health(server, monkeypatch, fronta=ZIVA_FRONTA, ponuky=[])
    assert data["stav"] == "degradovane"
    assert "chybaju_data_tyzdna" in data["problemy"]


def _stage_upcoming(server, store, start, end, count=20):
    from app.plan_calendar import bratislava_day
    from app.weekly_data import current_monday

    today = bratislava_day()
    week = current_monday(today)
    con = server.db()
    try:
        con.execute(
            """CREATE TABLE IF NOT EXISTS zber_staging_stav (
                   tyzden TEXT, obchod TEXT, stav TEXT, pocet INTEGER,
                   data_version INTEGER, failure_kind TEXT,
                   valid_from TEXT, valid_to TEXT,
                   PRIMARY KEY (tyzden, obchod)
               )"""
        )
        con.execute(
            """CREATE TABLE IF NOT EXISTS akcie_staging (
                   tyzden TEXT, obchod TEXT, valid_from TEXT, valid_to TEXT
               )"""
        )
        con.execute(
            """INSERT OR REPLACE INTO zber_staging_stav
               (tyzden, obchod, stav, pocet, data_version, failure_kind, valid_from, valid_to)
               VALUES (?, ?, 'ok', ?, 2, NULL, ?, ?)""",
            (week, store, count, start.isoformat(), end.isoformat()),
        )
        con.executemany(
            "INSERT INTO akcie_staging (tyzden, obchod, valid_from, valid_to) VALUES (?, ?, ?, ?)",
            [(week, store, start.isoformat(), end.isoformat()) for _ in range(count)],
        )
        con.commit()
    finally:
        con.close()
    return today


def test_health_nehlasi_chybu_obchodu_ked_je_buduci_letak_pripraveny(server, monkeypatch):
    from datetime import timedelta
    from app.plan_calendar import bratislava_day

    today = bratislava_day()
    _stage_upcoming(server, "Kaufland", today + timedelta(days=1), today + timedelta(days=5))
    data = _health(
        server, monkeypatch, fronta=ZIVA_FRONTA,
        ponuky=[{"obchod": "Tesco"}, {"obchod": "Lidl"}],
    )
    assert "chyba_obchod" not in data["problemy"]
    assert data["ponuky_podla_obchodu"]["Kaufland"] == 0


def test_health_hlasi_chybu_obchodu_ked_buduci_letak_nie_je_pripraveny(server, monkeypatch):
    data = _health(
        server, monkeypatch, fronta=ZIVA_FRONTA,
        ponuky=[{"obchod": "Tesco"}, {"obchod": "Lidl"}],
    )
    assert data["stav"] == "degradovane"
    assert "chyba_obchod" in data["problemy"]


def test_health_hlasi_chybu_ked_buduci_letak_zacina_neskor_ako_o_tri_dni(server, monkeypatch):
    from datetime import timedelta
    from app.plan_calendar import bratislava_day

    today = bratislava_day()
    _stage_upcoming(server, "Kaufland", today + timedelta(days=4), today + timedelta(days=8))
    data = _health(
        server, monkeypatch, fronta=ZIVA_FRONTA,
        ponuky=[{"obchod": "Tesco"}, {"obchod": "Lidl"}],
    )
    assert "chyba_obchod" in data["problemy"]
