#!/usr/bin/env python3
"""Zverejnenie aktuálnych letákov pri zmene slovenského dňa.

Samopull to spúšťa každých 10 minút. Bežná kontrola iba číta lokálnu databázu.
Bezplatná cesta používa overené predčítané letáky a oficiálny Kaufland; platené
čítanie môže spustiť iba existujúci ohraničený dozorca so všetkými jeho limitmi.
"""
import datetime
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

try:
    import zbierac_akcii as collector
    from plan_calendar import bratislava_day
except ImportError:
    from app import zbierac_akcii as collector
    from app.plan_calendar import bratislava_day


STORES = ("Kaufland", "Tesco", "Lidl")
MIN_OFFERS = 20
FREE_RETRY_SECONDS = 20 * 60
FALLBACK_RETRY_SECONDS = 60 * 60
MAX_FREE_ATTEMPTS = 6
MAX_FALLBACK_ATTEMPTS = 6


def log(message):
    print(f"[ZMENA DNA] {message}", flush=True)


def now_and_day():
    raw = os.environ.get("UVARSI_NOW_EPOCH")
    epoch = int(raw) if raw else int(time.time())
    override = os.environ.get("UVARSI_TODAY")
    day = (
        datetime.date.fromisoformat(override)
        if override
        else bratislava_day(datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc))
    )
    return epoch, day


def week_of(day):
    return (day - datetime.timedelta(days=day.weekday())).isoformat()


def active_bucket(con, store, day):
    """Najnovší zverejnený zber obchodu, ktorý má dnes dosť platných ponúk."""
    stamp = day.isoformat()
    rows = con.execute(
        """SELECT s.tyzden,s.collector_kind,s.source_fingerprint,s.valid_from,
                  s.valid_to,COUNT(a.id)
             FROM zber_stav s
             JOIN akcie a ON a.obchod=s.obchod AND a.tyzden=s.tyzden
            WHERE s.obchod=? AND s.stav='ok'
              AND COALESCE(s.data_version,0)>=2
              AND a.valid_from IS NOT NULL AND a.valid_to IS NOT NULL
              AND a.valid_from<=? AND ?<=a.valid_to
              AND (julianday(a.valid_to)-julianday(a.valid_from)+1)<=21
            GROUP BY s.tyzden
            ORDER BY s.tyzden DESC""",
        (store, stamp, stamp),
    ).fetchall()
    for row in rows:
        if row[0] <= week_of(day) and int(row[5]) >= MIN_OFFERS:
            return {
                "week": row[0],
                "collector_kind": row[1],
                "source_fingerprint": row[2],
                "valid_from": row[3],
                "valid_to": row[4],
            }
    return None


def newer_prepared(con, store, day, active):
    """Vopred prečítaný leták, ktorý už platí a je novší ako zverejnený."""
    if store == "Kaufland" or active is None:
        return None
    stamp = day.isoformat()
    try:
        rows = con.execute(
            """SELECT valid_from,valid_to,source_fingerprint,collector_kind
                 FROM letaky_kalendar
                WHERE obchod=? AND stav='precitany'
                  AND valid_from<=? AND ?<=valid_to
                ORDER BY valid_from DESC, updated DESC""",
            (store, stamp, stamp),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return None
        raise
    for row in rows:
        if (
            row[0] > str(active["valid_from"] or "")
            and row[2] != active["source_fingerprint"]
        ):
            return {"valid_from": row[0], "valid_to": row[1], "fingerprint": row[2]}
    return None


def upcoming_stage_ready(con, store, day):
    """True, keď staging drží ďalší leták so začiatkom do 3 dní."""
    checker = getattr(collector, "staged_upcoming_store_ready", None)
    if checker is None:
        return False
    try:
        return bool(checker(con, week_of(day), store, today=day))
    except Exception:
        return False


def inspect(con, day):
    result = {"active": {}, "missing": [], "newer": {}, "waiting": []}
    for store in STORES:
        active = active_bucket(con, store, day)
        result["active"][store] = active
        if active is None:
            if upcoming_stage_ready(con, store, day):
                result["waiting"].append(store)
            else:
                result["missing"].append(store)
        else:
            newer = newer_prepared(con, store, day, active)
            if newer:
                result["newer"][store] = newer
    return result


def read_only(database):
    uri = Path(database).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, timeout=20)
    con.row_factory = sqlite3.Row
    return con


def snapshot(database, day):
    con = read_only(database)
    try:
        return inspect(con, day)
    finally:
        con.close()


def _busy_claim(con, week, store):
    row = con.execute(
        "SELECT expires_at FROM zber_claim WHERE tyzden=? AND obchod=?",
        (week, store),
    ).fetchone()
    if row is None:
        return False
    try:
        expiry = datetime.datetime.fromisoformat(row[0])
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return True
    return expiry > datetime.datetime.now(datetime.timezone.utc)


def _staged_fingerprint(con, week, store):
    row = con.execute(
        "SELECT source_fingerprint,valid_from FROM zber_staging_stav "
        "WHERE tyzden=? AND obchod=?",
        (week, store),
    ).fetchone()
    return (row[0], row[1]) if row else (None, None)


def carry_active(con, week, store, day, active):
    """Prenes už zverejnené a dnes stále platné overené ponuky do stagingu."""
    if active is None:
        return False
    provenance = collector.CollectionProvenance(
        active["collector_kind"], active["source_fingerprint"],
        active["valid_from"], active["valid_to"],
    )
    if collector.staged_store_problem(
        con, week, store, today=day,
        expected_fingerprint=active["source_fingerprint"],
    ) is None:
        collector.clear_stale_stage_failure(con, week, store)
        return True

    if active["week"] == week:
        if collector.bootstrap_active_store_stage(
            con, week, store, today=day, expected_provenance=provenance
        ):
            return collector.staged_store_problem(con, week, store, today=day) is None
        return False

    # Leták z minulého týždňa (napr. Tesco streda–utorok) je už overený a
    # používatelia ho vidia. Prenesieme iba riadky, ktoré dnes ešte platia.
    if not collector._operational_source(store, active["collector_kind"]):
        return False
    if re.fullmatch(r"[0-9a-f]{64}", active["source_fingerprint"] or "") is None:
        return False
    try:
        start = datetime.date.fromisoformat(active["valid_from"])
        end = datetime.date.fromisoformat(active["valid_to"])
    except (TypeError, ValueError):
        return False
    if not start <= day <= end:
        return False

    cursor = con.execute(
        "SELECT * FROM akcie WHERE tyzden=? AND obchod=?",
        (active["week"], store),
    )
    columns = [column[0] for column in cursor.description]
    rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
    if any(
        not collector.offer_key_matches(row.get("offer_key"), active["week"], row)
        for row in rows
    ):
        return False
    urls = {row.get("source_url") for row in rows}
    if len(urls) != 1 or not collector._source_url_matches_collector(
        store, active["collector_kind"], next(iter(urls))
    ):
        return False
    offers = [
        {key: value for key, value in row.items()
         if key not in ("tyzden", "offer_key", "id", "created")}
        for row in rows
    ]
    collector.stage_store_collection(con, week, store, offers, provenance=provenance)
    return collector.staged_store_problem(con, week, store, today=day) is None


def _stage_kaufland(con, week, day, active, check_daily):
    store = "Kaufland"
    checked = True
    if check_daily or active is None:
        try:
            offers = collector.official_kaufland_offers(today=day)
            current = collector._current_facts(offers, day)
            if len(current) < collector.MIN_VERIFIED_OFFERS_PER_STORE:
                # Sviatočná medzera: dnes nič neplatí, ale zdroj už môže vrátiť
                # najbližší budúci leták. Pripravíme ho a nespúšťame fallback.
                if offers and all(
                    str(offer.get("valid_from") or "") > day.isoformat()
                    for offer in offers
                ):
                    collector.stage_store_collection(
                        con, week, store, offers,
                        provenance=collector._collection_provenance(offers),
                    )
                    if upcoming_stage_ready(con, store, day):
                        return True, True
                if upcoming_stage_ready(con, store, day):
                    collector.clear_stale_stage_failure(con, week, store)
                    return True, True
                raise ValueError("oficiálny Kaufland nemá dosť dnešných ponúk")
            if active is not None:
                published = [
                    dict(row) for row in con.execute(
                        "SELECT * FROM akcie WHERE tyzden=? AND obchod=?",
                        (active["week"], store),
                    ).fetchall()
                ]
                if current == collector._current_facts(published, day):
                    return carry_active(con, week, store, day, active), True
            collector.stage_store_collection(
                con, week, store, offers,
                provenance=collector._collection_provenance(offers),
            )
            if collector.staged_store_problem(con, week, store, today=day) is None:
                return True, True
            raise ValueError("nové ponuky Kauflandu neprešli kontrolou")
        except Exception as exc:
            if con.in_transaction:
                con.rollback()
            checked = False
            log(f"Kaufland: bezplatná kontrola zlyhala ({type(exc).__name__}: {exc})")
            if upcoming_stage_ready(con, store, day):
                collector.clear_stale_stage_failure(con, week, store)
                return True, False
    if active is not None:
        return carry_active(con, week, store, day, active), checked
    if upcoming_stage_ready(con, store, day):
        collector.clear_stale_stage_failure(con, week, store)
        return True, checked
    return collector.staged_store_problem(con, week, store, today=day) is None, checked


def _stage_leaflet(con, week, store, day, active, newer):
    staged_ok = collector.staged_store_problem(con, week, store, today=day) is None
    staged_fp, staged_from = _staged_fingerprint(con, week, store)

    if active is not None and newer is None:
        # Novší, už pripravený staging nezahadzujeme v prospech staršieho letáku.
        if staged_ok and str(staged_from or "") > str(active["valid_from"] or ""):
            collector.clear_stale_stage_failure(con, week, store)
            return True
        return carry_active(con, week, store, day, active)

    prepared = None
    try:
        prepared = collector.prepare_store_collection(store.lower(), today=day)
        provenance = prepared.provenance
        if not collector._operational_source(store, provenance.collector_kind):
            raise ValueError("aktuálny leták nemá schválený oficiálny zdroj")
        if not provenance.valid_from <= day.isoformat() <= provenance.valid_to:
            raise ValueError("leták dnes neplatí")
        collector.zapis_do_kalendara(con, store, prepared.manifest, day)

        if collector.staged_store_problem(
            con, week, store, today=day,
            expected_fingerprint=provenance.source_fingerprint,
        ) is None:
            collector.clear_stale_stage_failure(con, week, store)
            return True
        if collector.bootstrap_active_store_stage(
            con, week, store, today=day, expected_provenance=provenance
        ) and collector.staged_store_problem(
            con, week, store, today=day,
            expected_fingerprint=provenance.source_fingerprint,
        ) is None:
            return True
        if collector.stage_prefetched_leaflet(con, week, store, provenance):
            if collector.staged_store_problem(
                con, week, store, today=day,
                expected_fingerprint=provenance.source_fingerprint,
            ) is None:
                return True
        log(f"{store}: aktuálny leták nie je pripravený bez plateného čítania")
    except Exception as exc:
        if con.in_transaction:
            con.rollback()
        log(f"{store}: bezplatná príprava zlyhala ({type(exc).__name__}: {exc})")
    finally:
        if prepared is not None:
            cleanup = getattr(prepared.page_bytes, "cleanup", None)
            if cleanup is not None:
                cleanup()

    if active is not None:
        # Starší leták ešte platí. Ostáva zverejnený, kým sa nový nedá overiť.
        return carry_active(con, week, store, day, active)
    return False


def stage_free(day=None, check_daily=False):
    """Priprav staging iba z bezplatných alebo už overených údajov."""
    day = day or now_and_day()[1]
    week = week_of(day)
    con = collector.db()
    try:
        state = inspect(con, day)
        kaufland_checked = True
        for store in STORES:
            if _busy_claim(con, week, store):
                log(f"{store}: prebieha iný zber")
                return {"ready": False, "kaufland_checked": False, "changed": False}
            active = state["active"][store]
            try:
                if store == "Kaufland":
                    _, kaufland_checked = _stage_kaufland(
                        con, week, day, active, check_daily
                    )
                else:
                    _stage_leaflet(
                        con, week, store, day, active, state["newer"].get(store)
                    )
            except Exception as exc:
                if con.in_transaction:
                    con.rollback()
                log(f"{store}: staging zlyhal ({type(exc).__name__}: {exc})")
        ready, reasons = collector.staged_week_readiness(con, week, today=day)
        if not ready:
            log("bezplatné údaje zatiaľ nestačia: " + ", ".join(
                f"{store}={reason}" for store, reason in sorted(reasons.items())
            ))
        changed = False
        for store in STORES:
            active = state["active"][store]
            fingerprint, _ = _staged_fingerprint(con, week, store)
            if active is None or fingerprint != active["source_fingerprint"]:
                changed = True
        return {"ready": ready, "kaufland_checked": kaufland_checked, "changed": changed}
    finally:
        con.close()


@contextmanager
def try_lock(path):
    handle = open(path, "a+")
    acquired = False
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        yield handle if acquired else None
    finally:
        if acquired:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


class Runtime:
    def __init__(self):
        self.dir = Path(os.environ.get("UVARSI_DIR", "/opt/uvarsi"))
        self.database = os.environ.get("UVARSI_DB", str(self.dir / "uvarsi.db"))
        self.landing = os.environ.get(
            "UVARSI_LANDING_DATA", "/var/lib/uvarsi/landing_data.json"
        )
        self.index = os.environ.get("UVARSI_PUBLIC_INDEX", "/var/www/uvarsi/index.html")
        self.receipt = os.environ.get(
            "UVARSI_RECEIPT_REFRESH", str(self.dir / "refresh_blocek.py")
        )
        self.deploy = os.environ.get(
            "UVARSI_DEPLOY_STATE_SCRIPT", str(self.dir / "uvarsi-deploy-state.sh")
        )
        self.state_path = self.dir / ".zmena_dna_state"
        self.root = Path(__file__).resolve().parents[1]

    def env(self):
        env = dict(os.environ)
        env.update({
            "TZ": "Europe/Bratislava",
            "UVARSI_DB": str(self.database),
            "UVARSI_PUBLIC_INDEX": str(self.index),
            "UVARSI_LANDING_DATA": str(self.landing),
        })
        paths = [str(self.root), str(self.root / "app")]
        if env.get("PYTHONPATH"):
            paths.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(paths)
        return env

    def run(self, args, lock=None, capture=False):
        fds = (lock.fileno(),) if lock is not None else ()
        return subprocess.run(
            args, cwd=str(self.root), env=self.env(), check=False,
            text=True, stdout=subprocess.PIPE if capture else None,
            pass_fds=fds,
        )

    def receipt_current(self, lock=None):
        result = self.run([
            sys.executable, "-u", self.receipt, "--verify-current",
            self.landing, self.database,
        ], lock=lock, capture=True)
        return result.returncode == 0

    def publish_html(self, day, lock=None):
        if not Path(self.index).is_file():
            return True
        code = (
            "from datetime import date\n"
            "import json,sys\n"
            "from app.landing_data import load_landing_data\n"
            "from app.landing_static import publish_landing_html\n"
            "try:\n"
            " payload=load_landing_data(sys.argv[1])\n"
            "except (FileNotFoundError,json.JSONDecodeError,OSError,UnicodeDecodeError):\n"
            " payload=None\n"
            "publish_landing_html(sys.argv[2],payload,today=date.fromisoformat(sys.argv[3]))\n"
        )
        result = self.run(
            [sys.executable, "-c", code, self.landing, self.index, day.isoformat()],
            lock=lock,
        )
        if result.returncode:
            log("HTML bloček sa nepodarilo zosúladiť")
        return result.returncode == 0

    def load_state(self):
        try:
            value = json.loads(self.state_path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (FileNotFoundError, ValueError, OSError):
            return {}

    def save_state(self, state):
        temporary = self.state_path.with_name(
            f"{self.state_path.name}.tmp.{os.getpid()}"
        )
        try:
            temporary.write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")
            os.replace(temporary, self.state_path)
        finally:
            if temporary.exists():
                temporary.unlink()

    def release(self):
        try:
            return (self.dir / ".nasadene_sha").read_text(encoding="utf-8").strip()
        except OSError:
            return "-"


def _due(last, now, interval):
    try:
        last = int(last or 0)
    except (TypeError, ValueError):
        last = 0
    if not last:
        return True
    # Posun hodín dozadu nesmie kontrolu zablokovať natrvalo.
    return now < last or now - last >= interval


def publish_free(runtime, day, check_daily, lock):
    """Zavolaj bezplatnú prípravu cez wrapper, ktorý dodá Tesco bridge."""
    args = [
        os.environ.get("UVARSI_BASH", "/bin/bash"),
        runtime.deploy, "internal-free-stage",
    ]
    env = runtime.env()
    env["UVARSI_FREE_DAILY_CHECK"] = "1" if check_daily else "0"
    result = subprocess.run(
        args, cwd=str(runtime.root), env=env, check=False, text=True,
        stdout=subprocess.PIPE,
        pass_fds=(lock.fileno(),) if lock is not None else (),
    )
    output = result.stdout or ""
    if output:
        print(output, end="", flush=True)
    status = None
    for line in output.splitlines():
        if line.startswith("BEZPLATNY_STAGING="):
            try:
                status = json.loads(line.split("=", 1)[1])
            except ValueError:
                status = None
    if result.returncode != 0 or not isinstance(status, dict):
        return {"published": False, "kaufland_checked": False}

    # Príprava mohla trvať cez polnoc. Včerajší výber už nezverejníme.
    if now_and_day()[1] != day:
        log("počas prípravy sa zmenil deň — zverejnenie nechávam na ďalší beh")
        return {"published": False, "kaufland_checked": False}

    current = snapshot(runtime.database, day)
    published = False
    if status.get("ready"):
        if (
            not status.get("changed")
            and not current["missing"]
            and runtime.receipt_current(lock)
        ):
            published = True
        else:
            refresh = runtime.run(
                [sys.executable, "-u", runtime.receipt, runtime.landing], lock=lock
            )
            published = refresh.returncode == 0 and runtime.receipt_current(lock)
    elif not current["missing"]:
        if runtime.receipt_current(lock):
            published = True
        else:
            refresh = runtime.run([
                sys.executable, "-u", runtime.receipt,
                "--active-current-verified", runtime.landing,
            ], lock=lock)
            published = refresh.returncode == 0 and runtime.receipt_current(lock)
    if published:
        runtime.publish_html(day, lock)
    return {
        "published": published,
        "kaufland_checked": bool(status.get("kaufland_checked")),
    }


def needs_tesco(runtime, day):
    con = read_only(runtime.database)
    try:
        state = inspect(con, day)
        return "Tesco" in state["missing"] or "Tesco" in state["newer"]
    finally:
        con.close()


def tick(runtime=None, deploy=False):
    runtime = runtime or Runtime()
    if not Path(runtime.database).is_file():
        return 0
    now, day = now_and_day()

    with try_lock(runtime.dir / ".zmena_dna.lock") as tick_lock:
        if tick_lock is None:
            return 75 if deploy else 0

        state = runtime.load_state()
        release = runtime.release()
        new_day = state.get("day") != day.isoformat()
        if new_day or state.get("release") != release:
            state = {
                "day": day.isoformat(),
                "release": release,
                "free_attempts": 0,
                "fallback_attempts": 0,
                "last_free": 0,
                "last_fallback": 0,
                "kaufland_checked": (
                    bool(state.get("kaufland_checked")) if not new_day else False
                ),
                "html_ok": bool(state.get("html_ok")) if not new_day else False,
            }

        current = snapshot(runtime.database, day)
        if (
            not deploy
            and not current["missing"]
            and not current["newer"]
            and state.get("kaufland_checked")
            and state.get("html_ok")
            and state.get("complete")
        ):
            return 0

        free_due = (
            int(state.get("free_attempts", 0)) < MAX_FREE_ATTEMPTS
            and _due(state.get("last_free"), now, FREE_RETRY_SECONDS)
        )
        fallback_due = (
            not deploy
            and int(state.get("fallback_attempts", 0)) < MAX_FALLBACK_ATTEMPTS
            and _due(state.get("last_fallback"), now, FALLBACK_RETRY_SECONDS)
        )
        if deploy:
            free_due = True
        if not free_due and not fallback_due:
            return 0

        published = False
        with try_lock(runtime.dir / ".dozorca.lock") as supervisor_lock:
            if supervisor_lock is None:
                return 75 if deploy else 0

            if not state.get("html_ok"):
                # Aj keď nové údaje chýbajú, expirovaný bloček nesmie ostať aktuálny.
                state["html_ok"] = runtime.publish_html(day, supervisor_lock)

            if free_due:
                state["free_attempts"] = int(state.get("free_attempts", 0)) + 1
                state["last_free"] = now
                state["complete"] = False
                runtime.save_state(state)
                log(
                    f"{day.isoformat()}: kontrolujem aktuálne letáky"
                    + (
                        " — chýba " + ", ".join(current["missing"])
                        if current["missing"] else ""
                    )
                )
                result = publish_free(
                    runtime, day, not state.get("kaufland_checked"), supervisor_lock
                )
                published = result["published"]
                state["kaufland_checked"] = bool(
                    state.get("kaufland_checked") or result["kaufland_checked"]
                )
                if published:
                    state["html_ok"] = runtime.publish_html(day, supervisor_lock)

            current = snapshot(runtime.database, day)
            complete = (
                not current["missing"]
                and not current["newer"]
                and (published or runtime.receipt_current(supervisor_lock))
            )
            state["complete"] = bool(complete)
            runtime.save_state(state)

        if deploy:
            return 0 if published else 1

        # Platený alebo opravný zber iba vtedy, keď niektorý obchod naozaj chýba
        # alebo nie je aktuálny bloček. Prekrývajúci sa novší leták, ktorý sa
        # nedal bezplatne overiť, rieši existujúca denná kontrola.
        needs_fallback = bool(current["missing"]) or (
            not published
            and not runtime.receipt_current()
            and not current.get("waiting")
        )
        if needs_fallback and fallback_due and now_and_day()[1] == day:
            with try_lock(runtime.dir / ".dozorca.lock") as probe:
                if probe is None:
                    return 0
            state["fallback_attempts"] = int(state.get("fallback_attempts", 0)) + 1
            state["last_fallback"] = now
            runtime.save_state(state)
            log("spúšťam existujúceho dozorcu s jeho limitmi")
            env = runtime.env()
            env.pop("UVARSI_CODE_DEPLOY", None)
            env["UVARSI_OPERATIONAL_RUN"] = "1"
            subprocess.run(
                [os.environ.get("UVARSI_BASH", "/bin/bash"), runtime.deploy,
                 "run-supervisor"],
                cwd=str(runtime.root), env=env, check=False,
                pass_fds=(tick_lock.fileno(),),
            )
            current = snapshot(runtime.database, now_and_day()[1])
            if now_and_day()[1] == day:
                state["complete"] = bool(
                    not current["missing"]
                    and not current["newer"]
                    and runtime.receipt_current()
                )
                runtime.save_state(state)
        return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1 or argv[0] not in {
        "tick", "deploy", "stage-free", "needs-tesco"
    }:
        print("Použitie: zmena_dna.py tick|deploy|stage-free|needs-tesco", file=sys.stderr)
        return 64
    runtime = Runtime()
    if argv[0] == "needs-tesco":
        print("1" if needs_tesco(runtime, now_and_day()[1]) else "0")
        return 0
    if argv[0] == "stage-free":
        day = now_and_day()[1]
        collector.DB = runtime.database
        result = stage_free(
            day, check_daily=os.environ.get("UVARSI_FREE_DAILY_CHECK") == "1"
        )
        print("BEZPLATNY_STAGING=" + json.dumps(result, sort_keys=True), flush=True)
        return 0
    return tick(runtime, deploy=argv[0] == "deploy")


if __name__ == "__main__":
    raise SystemExit(main())
