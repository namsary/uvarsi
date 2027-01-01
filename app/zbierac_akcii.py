#!/usr/bin/env python3
"""
Uvar.si — ZBIERAČ AKCIÍ (beží raz týždenne pre VŠETKÝCH používateľov).

Prečíta letáky (Kaufland, Tesco, Lidl) cez vision a uloží VŠETKY nájdené
potravinové akcie do SQLite. Osobné plány sa potom skladajú z tejto databázy
lacnými textovými volaniami — takže jeden drahý beh týždenne obslúži
neobmedzený počet používateľov.

Zdroje strán letákov: oficiálne zdroje obchodov; agregátory iba ako núdzová záloha.
Beh:  /opt/uvarsi/venv/bin/python -u zbierac_akcii.py
Opravný beh jedného zdroja:  ... zbierac_akcii.py --store lidl
"""
import os, re, json, base64, datetime, hashlib, secrets, sqlite3, tempfile, time, requests
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from urllib.parse import quote, urlparse

try:
    from offer_data import (
        CURRENT_COLLECTION_DATA_VERSION,
        LOYALTY_PROGRAM_BY_STORE,
        MAX_FLYER_VALIDITY_DAYS,
        canonical_offer_key,
        migrate_akcie_schema,
        migrate_offer_staging_schema,
        offer_key_for,
        offer_key_matches,
        replace_active_week_from_staging,
        replace_store_week,
        stage_store_week,
        validate_offer,
    )
except ImportError:
    from app.offer_data import (
        CURRENT_COLLECTION_DATA_VERSION,
        LOYALTY_PROGRAM_BY_STORE,
        MAX_FLYER_VALIDITY_DAYS,
        canonical_offer_key,
        migrate_akcie_schema,
        migrate_offer_staging_schema,
        offer_key_for,
        offer_key_matches,
        replace_active_week_from_staging,
        replace_store_week,
        stage_store_week,
        validate_offer,
    )

try:
    import db_rezim
except ImportError:
    from app import db_rezim

try:
    import naklady
except ImportError:
    from app import naklady

try:
    import plan_jobs
except ImportError:
    from app import plan_jobs

try:
    import source_policy
except ImportError:
    from app import source_policy

try:
    from plan_calendar import bratislava_day, bratislava_monday
except ImportError:
    from app.plan_calendar import bratislava_day, bratislava_monday

DB = os.environ.get("UVARSI_DB", "/opt/uvarsi/uvarsi.db")
ENV_FILE = "/opt/uvarsi/uvarsi.env"

MODEL_READ = "claude-haiku-5-5"              # bežné presné čítanie potravinových strán
READ_EFFORT = "medium"
MODEL_READ_FALLBACK = "claude-sonnet-5-5"    # detailné overenie iba neistej alebo chybnej dávky
READ_FALLBACK_EFFORT = "high"
READ_TOKENS = 16000
MODEL_SCAN = "claude-haiku-5-5"              # lacné triedenie strán
SCAN_EFFORT = "low"
# Haiku 5.5 má adaptívne myslenie zapnuté predvolene. Triedenie strán vracia
# iba krátky zoznam čísel, takže myslenie vypíname (povolené pri effort <= high),
# aby ho 500-tokenový strop neodsekol.
SCAN_THINKING = {"type": "disabled"}
SCAN_TOKENS = 500

STORES = ["kaufland", "tesco", "lidl"]
MIN_VERIFIED_OFFERS_PER_STORE = 20
# Opravný zber nesmie minúť posledný povolený beh v deň, keď už zostávajúci
# denný rozpočet zjavne nestačí ani na jeden celý obchod. Je to spodná, nie
# cenová, rezervácia: presnú cenu určí až počet potravinových strán. Každé
# jednotlivé API volanie naďalej kontroluje tvrdý denný, týždenný aj mesačný
# strop v naklady.py.
MIN_START_BUDGET_PER_STORE_EUR = 1.00
SCAN_BATCH_SIZE = 12
READ_BATCH_SIZE = 4
READ_PX = 1500
SCAN_PX = 320
SKIP_SLUG = ("nova-predajna", "brozura", "back-to-school", "special",
             "shop", "nabytok", "zahrada")
PAGE_GAP_TOLERANCE = 3      # koľko po sebe chýbajúcich strán ešte preklenieme
MIN_PLAUSIBLE_PAGES = 8     # menej strán je podozrivé — zdroj je asi neúplný
MAX_PAGES = 200             # poistka proti nekonečnému prechádzaniu
LIDL_MAX_CANDIDATE_FLYERS = 5  # koľko letákov z prehľadu najviac skúsime
# Bežný Lidl leták má okolo 100 strán (101 v týždni od 5. 10. 2026), sviatočné
# vydania aj viac. Strop 120 by sviatočný týždeň zablokoval pre všetky obchody.
MAX_MANIFEST_PAGES = 200    # žiadny deklarovaný leták nejde nad tento strop do AI
# Na každých 20 strán letáku smie zdroj trvalo odmietnuť najviac jednu stranu
# (vždy aspoň jednu). Viac odmietnutých strán už je pokazený zdroj, nie výnimka.
DENIED_PAGES_PER_ALLOWED = 20
# Jednotlivú stranu skúsime pri overovaní obsahu stiahnuť viackrát. Testy
# pauzy vypínajú cez UVARSI_PAGE_RETRY_DELAYS="0,0".
PAGE_RETRY_DELAYS = (2.0, 5.0)
# Tesco CDN občas odmietne („Access Denied“) zakaždým iné strany (28. 10.: ráno
# 8, o hodinu 4 iné). Odmietnuté strany preto po pauze skúsime znova; ak ich je
# aj potom priveľa, je to dočasný výpadok zdroja, nie chybný leták — dozorca
# to skúsi o hodinu. Testy pauzy vypínajú cez UVARSI_DENIED_RETRY_DELAYS="0".
DENIED_RETRY_DELAYS = (20.0, 60.0, 120.0)
# Tesco bridge (Cloudflare worker aj kontrola nasadenia) pripúšťa 8..120 strán.
TESCO_MAX_MANIFEST_PAGES = 120
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
H = {"User-Agent": UA}
LIDL_OVERVIEW_URL = "https://www.lidl.sk/c/online-letak/"
LIDL_API_URL = "https://endpoints.leaflets.schwarz/v4/flyer"
TESCO_API_URL = "https://api.prod.retail.tesco.com/marketing/leaflets-be/graphql"
KAUFLAND_OFFERS_URL = (
    "https://predajne.kaufland.sk/aktualna-ponuka/prehlad.html"
    "?kloffer-week=current"
)
COLLECTION_DATA_VERSION = CURRENT_COLLECTION_DATA_VERSION
COLLECTION_LEASE_SECONDS = 30 * 60
OFFICIAL_COLLECTOR_BY_STORE = {
    "Kaufland": "official-kaufland-offers",
    "Tesco": "official-tesco-viewer",
    "Lidl": "official-lidl-viewer",
}


@dataclass(frozen=True)
class CollectionProvenance:
    collector_kind: str
    source_fingerprint: str
    valid_from: str
    valid_to: str


@dataclass(frozen=True)
class PreparedCollection:
    pages: list
    manifest: dict
    page_manifest: dict
    provenance: CollectionProvenance
    page_bytes: object | None = None


class PageByteSpool:
    """Disk-backed one-shot page cache; full flyers never accumulate in RAM."""

    def __init__(self):
        self._directory = tempfile.TemporaryDirectory(prefix="uvarsi-source-pages-")
        self._paths = {}

    def put(self, source_page, content):
        path = Path(self._directory.name) / f"page-{int(source_page):03d}.bin"
        path.write_bytes(content)
        self._paths[int(source_page)] = path

    def pop(self, source_page, default=None):
        path = self._paths.pop(int(source_page), None)
        if path is None:
            return default
        try:
            return path.read_bytes()
        finally:
            path.unlink(missing_ok=True)

    def get(self, source_page, default=None):
        path = self._paths.get(int(source_page))
        return path.read_bytes() if path is not None else default

    def cleanup(self):
        self._paths.clear()
        self._directory.cleanup()


class ManifestPreparationError(ValueError):
    """A free manifest failed validation, with safe identity when available."""

    def __init__(self, message, attempted_provenance=None):
        super().__init__(message)
        self.attempted_provenance = attempted_provenance


class TransientCollectionError(Exception):
    """Dočasný výpadok (API, sieť, rozpočet, zámok) — nie chyba letáku.

    Zámerne NIE JE ValueError: `main()` ho zapíše ako dočasné zlyhanie, takže
    ďalší beh obchod znova skúsi namiesto toho, aby ho do konca týždňa potlačil.
    """


class CollectionLeaseLost(RuntimeError):
    """Iný beh prevzal zámok obchodu — tento beh musí skončiť bez zápisu."""


def _is_transient_error(exc):
    """Pravda pre chyby, ktoré sa opravia samé: opakovanie ich môže prekonať."""
    if isinstance(exc, naklady.KreditVycerpany):
        return False
    if isinstance(exc, (
            TransientCollectionError,
            CollectionLeaseLost,
            naklady.RozpocetVycerpany,
            requests.RequestException,
            TimeoutError,
            ConnectionError,
    )):
        return True
    try:
        import anthropic
    except ImportError:
        return False

    def api_types(*names):
        found = (getattr(anthropic, name, None) for name in names)
        return tuple(kind for kind in found if isinstance(kind, type))

    transient = api_types(
        "APIConnectionError", "RateLimitError", "InternalServerError"
    )
    if transient and isinstance(exc, transient):
        return True
    status_error = api_types("APIStatusError")
    status = getattr(exc, "status_code", None)
    return (
        bool(status_error)
        and isinstance(exc, status_error)
        and isinstance(status, int)
        and (status in (408, 409, 429) or status >= 500)
    )


def _raise_if_transient(exc, message):
    if _is_transient_error(exc):
        raise TransientCollectionError(
            f"{message} ({type(exc).__name__}: {exc})"
        ) from exc


def log(*a):
    print(*a, flush=True)


def load_key():
    if os.environ.get("ANTHROPIC_API_KEY"):
        return os.environ["ANTHROPIC_API_KEY"]
    for line in open(ENV_FILE, encoding="utf-8"):
        if line.strip().startswith("ANTHROPIC_API_KEY"):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit("Chýba ANTHROPIC_API_KEY.")


# ---------------------------------------------------------------- databáza
SCHEMA = """
CREATE TABLE IF NOT EXISTS akcie (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  tyzden     TEXT NOT NULL,       -- ISO pondelok, napr. 2026-08-10
  obchod     TEXT NOT NULL,
  nazov      TEXT NOT NULL,
  kategoria  TEXT,                -- maso|zelenina|ovocie|mliecne|trvanlive|pecivo|ine
  cena       REAL,                -- akciová cena
  povodna    REAL,                -- bežná cena
  zlava      TEXT,                -- "−52 %" alebo "1+1"
  jednotka   TEXT,                -- ks|kg|l|balenie
  source_url TEXT,
  source_page INTEGER,
  valid_from TEXT,
  valid_to TEXT,
  offer_key TEXT,
  cena_s_kartou REAL,              -- nižšia cena iba s kartou/aplikáciou
  zlava_s_kartou TEXT,
  vernostny_program TEXT,
  minimalny_nakup REAL,
  podmienka_s_kartou TEXT,
  created    TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_akcie_tyzden ON akcie(tyzden);
CREATE INDEX IF NOT EXISTS idx_akcie_kat ON akcie(tyzden, kategoria);

-- Výsledok zberu PRE KAŽDÝ OBCHOD ZVLÁŠŤ. Bez toho sa čiastočný beh
-- (2 z 3 obchodov) nedá odlíšiť od úspešného: riadkov je dosť, dozorca
-- nič nespustí a appka celý týždeň ticho plánuje bez chýbajúceho obchodu.
CREATE TABLE IF NOT EXISTS zber_stav (
  tyzden  TEXT NOT NULL,
  obchod  TEXT NOT NULL,
  stav    TEXT NOT NULL,           -- 'ok' | 'fail'
  pocet   INTEGER NOT NULL DEFAULT 0,
  detail  TEXT,
  data_version INTEGER NOT NULL DEFAULT 1,
  collector_kind TEXT,
  source_fingerprint TEXT,
  valid_from TEXT,
  valid_to TEXT,
  updated TEXT DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (tyzden, obchod)
);

CREATE TABLE IF NOT EXISTS zber_staging_stav (
  tyzden  TEXT NOT NULL,
  obchod  TEXT NOT NULL,
  stav    TEXT NOT NULL,
  pocet   INTEGER NOT NULL DEFAULT 0,
  detail  TEXT,
  data_version INTEGER NOT NULL DEFAULT 1,
  collector_kind TEXT,
  source_fingerprint TEXT,
  valid_from TEXT,
  valid_to TEXT,
  attempted_collector_kind TEXT,
  attempted_fingerprint TEXT,
  attempted_valid_from TEXT,
  attempted_valid_to TEXT,
  failure_kind TEXT,
  failure_identity TEXT,
  updated TEXT DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (tyzden, obchod)
);

CREATE TABLE IF NOT EXISTS zber_claim (
  tyzden TEXT NOT NULL,
  obchod TEXT NOT NULL,
  owner TEXT NOT NULL,
  source_fingerprint TEXT NOT NULL,
  claimed_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  PRIMARY KEY (tyzden, obchod)
);

-- Kalendár letákov: každý leták, ktorý obchod zverejnil, s dátumami platnosti.
-- Lidl dáva leták na web už v piatok, platí od pondelka. Keď ho prečítame
-- vopred, v deň platnosti ho zverejníme hneď a bez ďalšieho plateného čítania
-- (incident 26. 10.: pondelok bez Lidla). Sviatky posúvajú dátumy — preto
-- sa riadime dátumami z letáku, nie pevným dňom v týždni.
CREATE TABLE IF NOT EXISTS letaky_kalendar (
  obchod TEXT NOT NULL,
  identita TEXT NOT NULL,
  valid_from TEXT NOT NULL,
  valid_to TEXT NOT NULL,
  source_url TEXT,
  prvy_raz_videny TEXT NOT NULL,
  naposledy_videny TEXT NOT NULL,
  stav TEXT NOT NULL DEFAULT 'ohlaseny',  -- ohlaseny | precitany | chyba
  source_fingerprint TEXT,
  collector_kind TEXT,
  pocet INTEGER,
  offers_json TEXT,
  chyba TEXT,
  pokusy INTEGER NOT NULL DEFAULT 0,
  updated TEXT DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (obchod, identita, valid_from, valid_to)
);
"""


def db():
    # Zberač píše dlhé dávky, kým appka číta. Bez WAL by si navzájom blokovali
    # databázu a bez timeoutu (default 5 s) by sa zberač vzdal skôr, než appka
    # stihne dokončiť transakciu — týždenný beh za 0,37 € by padol nadarmo.
    con = db_rezim.otvor(DB)
    con.executescript(SCHEMA)
    migrate_akcie_schema(con)
    migrate_offer_staging_schema(con)
    columns = {row[1] for row in con.execute("PRAGMA table_info(zber_stav)")}
    if "data_version" not in columns:
        con.execute(
            "ALTER TABLE zber_stav ADD COLUMN data_version INTEGER NOT NULL DEFAULT 1"
        )
    for name in ("collector_kind", "source_fingerprint", "valid_from", "valid_to"):
        if name not in columns:
            con.execute(f"ALTER TABLE zber_stav ADD COLUMN {name} TEXT")
    staging_columns = {
        row[1] for row in con.execute("PRAGMA table_info(zber_staging_stav)")
    }
    for name in (
        "attempted_collector_kind",
        "attempted_fingerprint",
        "attempted_valid_from",
        "attempted_valid_to",
        "failure_kind",
        "failure_identity",
    ):
        if name not in staging_columns:
            con.execute(f"ALTER TABLE zber_staging_stav ADD COLUMN {name} TEXT")
    naklady.migrate_naklady_schema(con)
    plan_jobs.migrate_plan_jobs_schema(con)
    return con


def business_day(now=None):
    """Dátum zberu je vždy slovenský, nezávisle od časovej zóny servera."""
    return bratislava_day(now)


def monday(now=None):
    return bratislava_monday(now)


def manifest_fingerprint(manifest):
    """Hash the finite flyer manifest, including every page/content identity."""
    if not isinstance(manifest, dict):
        raise ValueError("manifest fingerprint requires a manifest")
    pages = manifest.get("pages")
    if not isinstance(pages, list) or not pages:
        raise ValueError("manifest fingerprint requires pages")
    canonical_pages = []
    for page in pages:
        if not isinstance(page, dict):
            raise ValueError("manifest fingerprint requires page objects")
        def stable_media(value):
            if not isinstance(value, str):
                return value
            parsed = urlparse(value)
            if re.fullmatch(r"/v1/tesco/media/[A-Za-z0-9._-]+", parsed.path):
                # The bridge capability token expires and rotates; page number,
                # leaflet slug/validity and an optional content hash are stable.
                return f"{parsed.scheme}://{parsed.netloc}/v1/tesco/media/{{token}}"
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

        canonical_pages.append({
            "source_page": page.get("source_page"),
            "thumbnail_url": stable_media(page.get("thumbnail_url")),
            "image_url": stable_media(page.get("image_url")),
            "content_hash": page.get("content_hash"),
            "etag": page.get("etag"),
        })
    canonical_pages.sort(key=lambda page: page["source_page"])
    identity = {
        "source_url": manifest.get("source_url"),
        "collector_kind": manifest.get("collector_kind"),
        "source_identity": manifest.get("source_identity"),
        "content_identity": manifest.get("content_identity"),
        "attempt_state": manifest.get("attempt_state"),
        "valid_from": manifest.get("valid_from"),
        "valid_to": manifest.get("valid_to"),
        "declared_pages": manifest.get("declared_pages", len(canonical_pages)),
        "leaflet_format": manifest.get("leaflet_format"),
        "store_label": manifest.get("store_label"),
        "pages": canonical_pages,
    }
    encoded = json.dumps(
        identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def provenance_from_manifest(manifest):
    return CollectionProvenance(
        manifest["collector_kind"],
        manifest_fingerprint(manifest),
        manifest["valid_from"],
        manifest["valid_to"],
    )


def _operational_source(store, collector_kind):
    """Allow official beta collection without granting commercial approval.

    A separately reviewed facts feed may also operate. Payment readiness stays
    stricter and is evaluated only by ``source_policy.collection_is_approved``.
    """
    return (
        OFFICIAL_COLLECTOR_BY_STORE.get(str(store).capitalize()) == collector_kind
        or (
            collector_kind == "manual-reviewed-facts"
            and source_policy.approved_source(store, collector_kind)
        )
    )


def _approved_official_source(store, collector_kind):
    """Commercial approval used only in payment/policy identities."""
    return (
        OFFICIAL_COLLECTOR_BY_STORE.get(str(store).capitalize()) == collector_kind
        and source_policy.approved_source(store, collector_kind)
    )


def _source_url_matches_collector(store, collector_kind, source_url):
    """Bind provenance to the store without conflating review with transport."""
    derived_kind = source_policy.collector_kind_for_url(source_url)
    if collector_kind == "manual-reviewed-facts":
        return (
            source_policy.approved_source(store, collector_kind)
            and derived_kind == OFFICIAL_COLLECTOR_BY_STORE.get(str(store).capitalize())
        )
    return derived_kind == collector_kind


def deployed_release_identity():
    """Return the running release identity, never a manually bumped constant."""
    configured = os.environ.get("UVARSI_RELEASE_SHA", "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{7,64}", configured):
        return configured
    release_file = Path(__file__).resolve().parent.parent / ".nasadene_sha"
    try:
        recorded = release_file.read_text(encoding="ascii").strip().lower()
    except (OSError, UnicodeError):
        recorded = ""
    if re.fullmatch(r"[0-9a-f]{7,64}", recorded):
        return recorded
    return "collector-sha256:" + hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def source_policy_identity():
    """Hash the complete live policy registry and the policy implementation."""
    registry = []
    for (store, collector_kind), record in sorted(source_policy._REGISTRY.items()):
        registry.append({
            "store": store,
            "collector_kind": collector_kind,
            "record": dict(sorted(record.items())),
        })
    try:
        policy_code = hashlib.sha256(Path(source_policy.__file__).read_bytes()).hexdigest()
    except (OSError, TypeError):
        policy_code = "unavailable"
    payload = {
        "registry": registry,
        "status": source_policy.source_policy_status(),
        "policy_code_sha256": policy_code,
    }
    return hashlib.sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")).hexdigest()


def structural_failure_identity(store, provenance):
    """Identify bytes plus the policy/release decision that rejected them."""
    if not isinstance(provenance, CollectionProvenance):
        raise ValueError("structural failure identity requires provenance")
    payload = {
        "store": str(store).strip().capitalize(),
        "collector_kind": provenance.collector_kind,
        "source_fingerprint": provenance.source_fingerprint,
        "approved": _approved_official_source(store, provenance.collector_kind),
        "data_version": COLLECTION_DATA_VERSION,
        "release": deployed_release_identity(),
        "source_policy": source_policy_identity(),
    }
    return hashlib.sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- zdroje strán
def parse_finite_validity(text):
    if not isinstance(text, str):
        raise ValueError("zdroj nemá konečnú platnosť")

    iso = re.search(r"(\d{4}-\d{2}-\d{2}).{0,40}?(\d{4}-\d{2}-\d{2})", text)
    european = re.search(
        r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4}).{0,40}?"
        r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})",
        text,
    )
    try:
        if iso:
            valid_from = datetime.date.fromisoformat(iso.group(1))
            valid_to = datetime.date.fromisoformat(iso.group(2))
        elif european:
            valid_from = datetime.date(int(european.group(3)), int(european.group(2)), int(european.group(1)))
            valid_to = datetime.date(int(european.group(6)), int(european.group(5)), int(european.group(4)))
        else:
            raise ValueError("zdroj nemá konečnú platnosť")
    except ValueError as exc:
        raise ValueError("zdroj má nečitateľnú platnosť") from exc
    if valid_from > valid_to:
        raise ValueError("začiatok platnosti je po konci platnosti")
    return valid_from.isoformat(), valid_to.isoformat()


_LABELLED_FROM = re.compile(
    r'(?:validFrom|valid_from|valid-from|platnost_od|platnost-od|dateFrom)"?\s*[:=]\s*"?'
    r'(\d{4}-\d{2}-\d{2})',
    re.I,
)
_LABELLED_TO = re.compile(
    r'(?:validThrough|validTo|valid_to|valid-to|validUntil|platnost_do|platnost-do|dateTo)"?\s*[:=]\s*"?'
    r'(\d{4}-\d{2}-\d{2})',
    re.I,
)


def kupino_flyer_validity(slug, page_html):
    """Platnosť VYBRANÉHO letáku — nikdy nie z indexu obchodu.

    kupino uvádza rozsah platnosti v slugu samotného letáku. To je jediné
    miesto, ktoré preukázateľne patrí TOMUTO letáku; index obchodu aj samotná
    stránka obsahujú aj konkurenčné letáky, takže dátum nájdený kdekoľvek v
    HTML môže patriť inému letáku. Keď slug rozsah nenesie, prijmeme iba
    explicitne označenú (strojovo čitateľnú) platnosť na stránke letáku, a to
    len vtedy, keď je na stránke JEDINÁ — inak leták odmietneme.
    Radšej žiadny leták než leták s cudzími dátumami.
    """
    try:
        return parse_finite_validity(slug)
    except ValueError:
        pass

    starts = set(_LABELLED_FROM.findall(page_html or ""))
    ends = set(_LABELLED_TO.findall(page_html or ""))
    if len(starts) != 1 or len(ends) != 1:
        raise ValueError("leták nemá jednoznačnú vlastnú platnosť")
    return parse_finite_validity(f"{starts.pop()} {ends.pop()}")


def kupino_meta(store):
    base = "https://www.kupino.sk"
    idx = requests.get(f"{base}/letaky/{store}", headers=H, timeout=20).text
    cands = re.findall(r'href="(/letak/' + store + r'-letak[a-z0-9-]*)"', idx)
    cands += re.findall(r'href="(/letak/[a-z0-9-]*' + store + r'[a-z0-9-]*)"', idx)
    slug = next((c for c in cands if not any(b in c for b in SKIP_SLUG)), None)
    if not slug:
        return None
    pg = requests.get(f"{base}{slug}/strana-2", headers=H, timeout=20).text
    om = re.search(r'img\.kupino\.sk/letaky/(\d+)/thumbs/([a-z0-9-]+)-1_320\.jpg', pg)
    if not om:
        return None
    valid_from, valid_to = kupino_flyer_validity(slug, pg)
    return {
        "flyer_id": om.group(1),
        "image_name": om.group(2),
        "source_url": f"{base}{slug}",
        "collector_kind": "kupino-aggregator",
        "valid_from": valid_from,
        "valid_to": valid_to,
    }


def flyer_is_current(valid_from, valid_to, today):
    """Leták je použiteľný, len ak DNES spadá do jeho platnosti."""
    return valid_from <= today.isoformat() <= valid_to


def _safe_lidl_image_url(value):
    if not isinstance(value, str):
        return None
    parsed = urlparse(value)
    if parsed.scheme != "https" or parsed.hostname not in {
        "imgproxy.leaflets.schwarz",
        "assets.leaflets.schwarz",
    }:
        return None
    return value


def _received_manifest_digest(value):
    """Hash received free metadata without retaining its raw values or tokens."""
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=lambda item: f"<{type(item).__name__}>",
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _best_effort_received_validity(raw_from, raw_to):
    if not isinstance(raw_from, str) or not isinstance(raw_to, str):
        return None, None
    try:
        return parse_finite_validity(f"{raw_from[:10]} {raw_to[:10]}")
    except ValueError:
        return None, None


def _partial_official_provenance(
    *, collector_kind, source_url, source_identity, raw_from, raw_to,
    received_manifest,
):
    """Build a failure-only fingerprint from metadata actually received upstream."""
    digest = _received_manifest_digest(received_manifest)
    valid_from, valid_to = _best_effort_received_validity(raw_from, raw_to)
    manifest = {
        "source_url": source_url,
        "collector_kind": collector_kind,
        "source_identity": source_identity or f"received-manifest-sha256:{digest}",
        "valid_from": valid_from,
        "valid_to": valid_to,
        "declared_pages": 1,
        # This is deliberately a failure-only sentinel, never an active page.
        # Its hash proves which received manifest was rejected without inventing
        # source bytes or persisting capability URLs from the Tesco bridge.
        "pages": [{"source_page": 1, "content_hash": digest}],
        "attempt_state": {
            "phase": "official-manifest-validation",
            "received_manifest_sha256": digest,
        },
    }
    return provenance_from_manifest(manifest)


def _lidl_attempted_provenance(slug, flyer):
    flyer_id = flyer.get("id") if isinstance(flyer, dict) else None
    source_identity = (
        f"lidl-flyer:{flyer_id}"
        if isinstance(flyer_id, str)
        and re.fullmatch(r"[A-Za-z0-9._-]{1,200}", flyer_id)
        else None
    )
    source_url = flyer.get("flyerUrlAbsolute") if isinstance(flyer, dict) else None
    try:
        parsed_source = urlparse(source_url) if isinstance(source_url, str) else None
        source_host = parsed_source.hostname if parsed_source else None
    except ValueError:
        parsed_source = None
        source_host = None
    if (
        not parsed_source
        or parsed_source.scheme != "https"
        or source_host != "www.lidl.sk"
    ):
        source_url = f"https://www.lidl.sk/l/sk/letak/{quote(slug, safe='-')}/view/flyer/page/1"
    return _partial_official_provenance(
        collector_kind="official-lidl-viewer",
        source_url=source_url,
        source_identity=source_identity,
        raw_from=flyer.get("offerStartDate") if isinstance(flyer, dict) else None,
        raw_to=flyer.get("offerEndDate") if isinstance(flyer, dict) else None,
        received_manifest=flyer,
    )


def official_lidl_pages(today=None):
    """Read the national weekly flyer from Lidl's own public viewer API.

    The overview supplies the current weekly slug.  The viewer endpoint then
    supplies a finite offer window and a complete, explicitly numbered page
    manifest.  We never guess hashes or stop after the first missing image.
    """
    today = today or business_day()
    overview = requests.get(LIDL_OVERVIEW_URL, headers=H, timeout=30).text
    slugs = re.findall(
        r'href=["\'](?:https://www\.lidl\.sk)?/l/sk/letak/'
        r'(online-letak-platny-od-[^/"\'?]+)/(?:ar/1|view/flyer/page/1)',
        overview,
        flags=re.I,
    )
    candidates = list(dict.fromkeys(slugs))[:LIDL_MAX_CANDIDATE_FLYERS]
    if not candidates:
        raise ValueError("oficiálna stránka neuvádza aktuálny týždenný leták")
    # Lidl zverejňuje leták na ďalší týždeň ešte pred koncom aktuálneho a môže
    # ho uviesť ako prvý. Neplatný dnes nie je chyba letáku — skúsime ďalší.
    first_not_current = None
    for slug in candidates:
        try:
            return _official_lidl_pages_for_slug(slug, today)
        except (_LidlFlyerNotActive, _LidlFlyerOutsideWindow) as exc:
            if first_not_current is None:
                first_not_current = exc
    raise first_not_current


class _LidlFlyerNotActive(ManifestPreparationError):
    """Lidl označil leták ako neaktívny (napr. leták na budúci týždeň)."""


class _LidlFlyerOutsideWindow(ValueError):
    """Platnosť ponuky letáku dnešný deň nezahŕňa."""


def _official_lidl_pages_for_slug(slug, today):
    endpoint = f"{LIDL_API_URL}?flyer_identifier={quote(slug, safe='')}"
    payload = requests.get(endpoint, headers=H, timeout=30).json()
    flyer = payload.get("flyer") if isinstance(payload, dict) and payload.get("success") is True else None
    attempted = _lidl_attempted_provenance(
        slug, flyer if isinstance(flyer, dict) else payload
    )
    if not isinstance(flyer, dict):
        raise ManifestPreparationError(
            "oficiálny endpoint nevrátil leták", attempted
        )
    if flyer.get("apiCountryCode") != "SK":
        raise ManifestPreparationError(
            "oficiálny endpoint vrátil leták pre inú krajinu", attempted
        )
    if flyer.get("isActive") is not True or flyer.get("status") != "current":
        raise _LidlFlyerNotActive(
            "oficiálny endpoint neoznačil leták ako aktuálny", attempted
        )
    flyer_id = flyer.get("id")
    if (
        not isinstance(flyer_id, str)
        or not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", flyer_id)
    ):
        raise ManifestPreparationError(
            "oficiálny leták nemá pevnú identitu obsahu", attempted
        )

    raw_from = flyer.get("offerStartDate")
    raw_to = flyer.get("offerEndDate")
    if not isinstance(raw_from, str) or not isinstance(raw_to, str):
        raise ManifestPreparationError(
            "oficiálny leták nemá konečnú platnosť ponuky", attempted
        )
    try:
        valid_from, valid_to = parse_finite_validity(f"{raw_from[:10]} {raw_to[:10]}")
    except ValueError as exc:
        raise ManifestPreparationError(str(exc), attempted) from exc
    if not flyer_is_current(valid_from, valid_to, today):
        raise _LidlFlyerOutsideWindow(
            f"oficiálny leták dnes neplatí ({valid_from} – {valid_to})"
        )

    raw_pages = flyer.get("pages")
    if not isinstance(raw_pages, list):
        raise ManifestPreparationError(
            "oficiálny leták nemá zoznam strán", attempted
        )
    normalized = []
    seen = set()
    for item in raw_pages:
        if not isinstance(item, dict) or isinstance(item.get("number"), bool):
            raise ManifestPreparationError(
                "oficiálny leták má neplatné číslo strany", attempted
            )
        try:
            number = int(item["number"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ManifestPreparationError(
                "oficiálny leták má neplatné číslo strany", attempted
            ) from exc
        thumbnail = _safe_lidl_image_url(item.get("thumbnail") or item.get("image"))
        image = _safe_lidl_image_url(item.get("zoom") or item.get("image"))
        if number < 1 or number in seen or not thumbnail or not image:
            raise ManifestPreparationError(
                "oficiálny leták má neúplný manifest strán", attempted
            )
        seen.add(number)
        normalized.append((number, thumbnail, image))
    normalized.sort(key=lambda row: row[0])
    if len(normalized) < MIN_PLAUSIBLE_PAGES:
        raise ManifestPreparationError(
            "oficiálny týždenný leták má podozrivo málo strán", attempted
        )
    if [row[0] for row in normalized] != list(range(1, len(normalized) + 1)):
        raise ManifestPreparationError(
            "oficiálnemu letáku chýbajú strany", attempted
        )

    source_url = flyer.get("flyerUrlAbsolute")
    parsed_source = urlparse(source_url) if isinstance(source_url, str) else None
    if not parsed_source or parsed_source.scheme != "https" or parsed_source.hostname != "www.lidl.sk":
        source_url = f"https://www.lidl.sk/l/sk/letak/{slug}/view/flyer/page/1"
    pages = [(thumbnail, image) for _, thumbnail, image in normalized]
    manifest = {
        "source_url": source_url,
        "collector_kind": "official-lidl-viewer",
        "source_identity": f"lidl-flyer:{flyer_id}",
        "valid_from": valid_from,
        "valid_to": valid_to,
        "declared_pages": len(normalized),
        "pages": [
            {
                "source_page": number,
                "thumbnail_url": thumbnail,
                "image_url": image,
            }
            for number, thumbnail, image in normalized
        ],
    }
    return pages, manifest


def _safe_tesco_media_url(value, suffix):
    if not isinstance(value, str) or value != value.strip():
        return None
    try:
        parsed = urlparse(value)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or parsed.hostname != "digitalcontent.api.tesco.com"
        or parsed.username
        or parsed.password
        or port
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith("/v2/media/dotcom-hu/")
        or not parsed.path.lower().endswith(suffix)
    ):
        return None
    return value


def _tesco_bridge_config():
    raw_url = os.environ.get("UVARSI_TESCO_BRIDGE_URL", "").strip()
    secret = os.environ.get("UVARSI_TESCO_BRIDGE_SECRET", "")
    if bool(raw_url) != bool(secret):
        raise ValueError("Tesco bridge nie je úplne nakonfigurovaný")
    if not raw_url:
        return None
    try:
        parsed = urlparse(raw_url)
        port = parsed.port
    except ValueError:
        raise ValueError("Tesco bridge má neplatnú adresu") from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or port
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
    ):
        raise ValueError("Tesco bridge má neplatnú adresu")
    return raw_url.rstrip("/"), secret


def _production_environment():
    return os.environ.get("UVARSI_ENV", "").strip().lower() == "production"


def _safe_tesco_bridge_media_url(value, bridge_url):
    if not isinstance(value, str) or value != value.strip():
        return None
    try:
        parsed = urlparse(value)
        bridge = urlparse(bridge_url)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != bridge.scheme
        or parsed.hostname != bridge.hostname
        or parsed.username
        or parsed.password
        or port
        or parsed.query
        or parsed.fragment
        or not re.fullmatch(r"/v1/tesco/media/[A-Za-z0-9._-]{1,4096}", parsed.path)
    ):
        return None
    return value


def _direct_tesco_candidates(today, leaflet_format):
    after = f"{today.isoformat()}T00:00:00.000Z"
    query = f'''query CurrentSlovakLeaflets {{
      leaflets(options: {{ filter: {{
        country: {{ eq: sk }}
        type: {{ eq: {leaflet_format} }}
        validTo: {{ after: "{after}" }}
      }} }}) {{
        totalItems
        items {{
          __typename id country countryId leafletUrl pages {{ pagePNG }}
          promoP1Name slug type validFrom validTo
        }}
      }}
    }}'''
    try:
        response = requests.post(
            TESCO_API_URL,
            headers={**H, "Accept": "application/json", "Content-Type": "application/json"},
            json={"query": query},
            timeout=30,
        )
        if getattr(response, "status_code", 200) != 200:
            raise ValueError("status")
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("errors"):
            raise ValueError("payload")
        raw_items = payload["data"]["leaflets"]["items"]
    except Exception:
        raise ValueError("oficiálne Tesco API nevrátilo zoznam letákov") from None
    if not isinstance(raw_items, list):
        raise ValueError("oficiálne Tesco API nemá zoznam letákov")
    return raw_items, None


def _bridge_tesco_candidates(today, leaflet_format, bridge_url, secret):
    status = None
    try:
        response = requests.post(
            f"{bridge_url}/v1/tesco/leaflets",
            headers={
                "Accept": "application/json",
                "X-Uvarsi-Bridge-Token": secret,
                "Content-Type": "application/json",
            },
            json={"date": today.isoformat(), "format": leaflet_format},
            timeout=30,
        )
        status = getattr(response, "status_code", 200)
        if status != 200:
            raise ValueError("status")
        payload = response.json()
        leaflet = payload.get("leaflet") if isinstance(payload, dict) else None
        if not isinstance(leaflet, dict):
            raise ValueError("payload")
    except requests.RequestException as exc:
        # Nikdy neprebaľujeme text cudzej výnimky: mohol by obsahovať hlavičky.
        raise TransientCollectionError(
            f"Tesco bridge je dočasne nedostupný ({type(exc).__name__})"
        ) from None
    except Exception:
        if status in _TRANSIENT_HTTP_STATUSES:
            raise TransientCollectionError(
                f"Tesco bridge je dočasne nedostupný (HTTP {status})"
            ) from None
        raise ValueError("Tesco bridge nevrátil platný manifest") from None
    return [leaflet], bridge_url


def _canonical_tesco_candidate(value, leaflet_format, bridge_url=None):
    if not isinstance(value, dict):
        raise ValueError("Tesco kandidát nie je objekt")
    if bridge_url is not None:
        country = value.get("country")
        candidate_format = value.get("format")
        slug = value.get("slug")
        raw_from, raw_to = value.get("valid_from"), value.get("valid_to")
        source_url = value.get("source_url")
        declared_pages = value.get("declared_pages")
        raw_pages = value.get("pages")
        source_identity = value.get("source_identity")
        if source_identity is not None and (
            not isinstance(source_identity, str)
            or not re.fullmatch(r"[A-Za-z0-9:._-]{1,300}", source_identity)
        ):
            raise ValueError("Tesco bridge vrátil neplatnú identitu obsahu")
        if not isinstance(raw_pages, list):
            raise ValueError("Tesco kandidát nemá manifest strán")
        pages = []
        for page in raw_pages:
            if not isinstance(page, dict):
                raise ValueError("Tesco kandidát má neplatnú stranu")
            number = page.get("source_page")
            thumbnail = _safe_tesco_bridge_media_url(page.get("thumbnail_url"), bridge_url)
            image = _safe_tesco_bridge_media_url(page.get("image_url"), bridge_url)
            if not thumbnail or not image:
                raise ValueError("Tesco bridge vrátil neplatnú adresu strany")
            pages.append((number, thumbnail, image))
    else:
        if value.get("__typename") != "Leaflet":
            raise ValueError("Tesco kandidát nemá správny typ")
        country = value.get("country")
        candidate_format = value.get("type")
        slug = value.get("slug")
        raw_from, raw_to = value.get("validFrom"), value.get("validTo")
        leaflet_id = value.get("id")
        if (
            isinstance(leaflet_id, bool)
            or not isinstance(leaflet_id, (int, str))
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", str(leaflet_id))
        ):
            raise ValueError("Tesco kandidát nemá pevnú identitu obsahu")
        source_identity = f"tesco-leaflet:{leaflet_id}"
        if not _safe_tesco_media_url(value.get("leafletUrl"), ".pdf"):
            raise ValueError("Tesco kandidát nemá dôveryhodný PDF súbor")
        segment = "hypermarkety" if candidate_format == "HM" else "supermarkety"
        source_url = (
            "https://www.tesco.sk/akciove-ponuky/letaky-a-katalogy/"
            f"{segment}/{slug}/1"
        )
        raw_pages = value.get("pages")
        if not isinstance(raw_pages, list):
            raise ValueError("Tesco kandidát nemá manifest strán")
        pages = []
        for page in raw_pages:
            image = _safe_tesco_media_url(
                page.get("pagePNG") if isinstance(page, dict) else None,
                ".jpeg",
            )
            parsed = urlparse(image) if image else None
            match = re.search(r"\.([1-9]\d*)\.jpeg$", parsed.path, re.I) if parsed else None
            if not match:
                raise ValueError("Tesco kandidát má neplatnú stranu")
            pages.append((int(match.group(1)), image, image))
        declared_pages = len(pages)

    if country != "sk" or candidate_format != leaflet_format:
        raise ValueError("Tesco kandidát nesedí s požadovaným formátom")
    if not isinstance(slug, str) or not re.fullmatch(
        r"tesco-letak-\d{4}-\d{2}-\d{2}", slug
    ):
        raise ValueError("Tesco kandidát má neplatný slug")
    if not isinstance(raw_from, str) or not isinstance(raw_to, str):
        raise ValueError("Tesco kandidát nemá konečnú platnosť")
    valid_from, valid_to = parse_finite_validity(f"{raw_from[:10]} {raw_to[:10]}")
    expected_segment = "hypermarkety" if leaflet_format == "HM" else "supermarkety"
    expected_source = (
        "https://www.tesco.sk/akciove-ponuky/letaky-a-katalogy/"
        f"{expected_segment}/{slug}/1"
    )
    if source_url != expected_source:
        raise ValueError("Tesco kandidát nemá oficiálnu provenienciu")
    if (
        isinstance(declared_pages, bool)
        or not isinstance(declared_pages, int)
        or declared_pages != len(pages)
        or not MIN_PLAUSIBLE_PAGES <= len(pages) <= TESCO_MAX_MANIFEST_PAGES
    ):
        raise ValueError("Tesco kandidát má neplatný počet strán")
    pages.sort(key=lambda row: row[0] if isinstance(row[0], int) else -1)
    if [row[0] for row in pages] != list(range(1, len(pages) + 1)):
        raise ValueError("Tesco kandidát nemá súvislý manifest strán")
    return {
        "format": leaflet_format,
        "slug": slug,
        "valid_from": valid_from,
        "valid_to": valid_to,
        "source_url": source_url,
        "source_identity": source_identity,
        "pages": pages,
    }


def _normalize_official_tesco_leaflet(flyer, today, leaflet_format="HM", bridge_url=None):
    candidate = _canonical_tesco_candidate(flyer, leaflet_format, bridge_url)
    if not flyer_is_current(candidate["valid_from"], candidate["valid_to"], today):
        raise ValueError("Tesco kandidát dnes neplatí")
    return candidate


def _tesco_attempted_provenance(value, leaflet_format, bridge_url=None):
    """Preserve a target flyer's safe identity before strict page validation."""
    if not isinstance(value, dict):
        return None
    if bridge_url is not None:
        candidate_format = value.get("format")
        raw_from, raw_to = value.get("valid_from"), value.get("valid_to")
        source_identity = value.get("source_identity")
    else:
        candidate_format = value.get("type")
        raw_from, raw_to = value.get("validFrom"), value.get("validTo")
        leaflet_id = value.get("id")
        source_identity = (
            f"tesco-leaflet:{leaflet_id}"
            if not isinstance(leaflet_id, bool)
            and isinstance(leaflet_id, (int, str))
            and re.fullmatch(r"[A-Za-z0-9._-]{1,200}", str(leaflet_id))
            else None
        )
    # A valid leaflet of the other Tesco format is not a failed attempt for
    # this collection target and must not suppress the requested format.
    if candidate_format != leaflet_format:
        return None
    if source_identity is not None and (
        not isinstance(source_identity, str)
        or not re.fullmatch(r"[A-Za-z0-9:._-]{1,300}", source_identity)
    ):
        source_identity = None
    slug = value.get("slug")
    if isinstance(slug, str) and re.fullmatch(
        r"tesco-letak-\d{4}-\d{2}-\d{2}", slug
    ):
        segment = "hypermarkety" if leaflet_format == "HM" else "supermarkety"
        source_url = (
            "https://www.tesco.sk/akciove-ponuky/letaky-a-katalogy/"
            f"{segment}/{slug}/1"
        )
    else:
        source_url = "https://www.tesco.sk/akciove-ponuky/letaky-a-katalogy/"
    return _partial_official_provenance(
        collector_kind="official-tesco-viewer",
        source_url=source_url,
        source_identity=source_identity,
        raw_from=raw_from,
        raw_to=raw_to,
        received_manifest=value,
    )


def official_tesco_pages(today=None, leaflet_format="HM"):
    """Read one exact current Tesco format through the bridge or local diagnostics."""
    today = today or business_day()
    if not isinstance(today, datetime.date) or isinstance(today, datetime.datetime):
        raise ValueError("dátum Tesco letáka nie je platný deň")
    if leaflet_format not in {"HM", "SM"}:
        raise ValueError("formát Tesco letáka musí byť HM alebo SM")

    config = _tesco_bridge_config()
    if config:
        raw_items, bridge_url = _bridge_tesco_candidates(
            today, leaflet_format, config[0], config[1]
        )
    elif _production_environment():
        raise ValueError("produkčný Tesco zber vyžaduje oficiálny bridge")
    else:
        raw_items, bridge_url = _direct_tesco_candidates(today, leaflet_format)

    candidates = []
    rejected_attempts = []
    for value in raw_items:
        attempted = _tesco_attempted_provenance(
            value, leaflet_format, bridge_url
        )
        try:
            candidate = _canonical_tesco_candidate(
                value, leaflet_format, bridge_url
            )
        except (TypeError, ValueError):
            # Kandidáti sa posudzujú izolovane; chybný nesmie zahodiť zdravý.
            if attempted is not None:
                rejected_attempts.append(attempted)
            continue
        if flyer_is_current(candidate["valid_from"], candidate["valid_to"], today):
            candidates.append(candidate)
    if not candidates:
        if rejected_attempts:
            rejected_attempts.sort(
                key=lambda item: (
                    item.valid_from or "",
                    item.valid_to or "",
                    item.source_fingerprint,
                ),
                reverse=True,
            )
            raise ManifestPreparationError(
                "oficiálna stránka Tesca neuvádza aktuálny týždenný leták "
                "s platným manifestom",
                rejected_attempts[0],
            )
        raise ValueError(
            "oficiálna stránka Tesca neuvádza aktuálny týždenný leták "
            "s platným manifestom"
        )
    candidates.sort(
        key=lambda item: (item["valid_from"], len(item["pages"])),
        reverse=True,
    )
    flyer = candidates[0]
    pages = [(thumbnail, image) for _, thumbnail, image in flyer["pages"]]
    manifest = {
        "source_url": flyer["source_url"],
        "collector_kind": "official-tesco-viewer",
        "source_identity": flyer.get("source_identity"),
        "valid_from": flyer["valid_from"],
        "valid_to": flyer["valid_to"],
        "declared_pages": len(pages),
        "leaflet_format": flyer["format"],
        "store_label": (
            "Tesco hypermarket" if flyer["format"] == "HM" else "Tesco supermarket"
        ),
        "pages": [
            {
                "source_page": number,
                "thumbnail_url": thumbnail,
                "image_url": image,
            }
            for number, thumbnail, image in flyer["pages"]
        ],
    }
    return pages, manifest


_KAUFLAND_FOOD_CATEGORIES = (
    "Čerstvé ovocie a zelenina",
    "Mäso, hydina, údeniny",
    "Čerstvé ryby",
    "Čerstvé výrobky",
    "Mrazené výrobky",
    "Lahôdky",
    "Trvanlivé potraviny",
    "Pečivo",
    "Káva, čaj, sladké, slané",
    "Nápoje",
    "Kaufland Card XTRA",
    "Ponuka OD DO",
    "Proteín",
    "Aktuálna ponuka",
    "Polovičné ceny",
)
_KAUFLAND_PLANT_WORDS = (
    "kvetináč", "kytica", "ruža", "ľalia", "chryzantém", "antúria",
    "orchidea", "azalka", "hortenzia", "cyklámen", "okrasná tráva",
)
_KAUFLAND_ALCOHOL_WORDS = (
    "alk.", "alkohol", "víno", "pivo", "liehovina", "destilát",
    "slivovica", "vodka", "rum", "whisky", "gin",
)
_KAUFLAND_NONFOOD_WORDS = (
    "panvica", "hrniec", "naberačka", "obracačka", "šampón", "kondicionér",
    "zubná pasta", "plienky", "granuly pre psa", "granuly pre mačku", "vysávač",
    "kanvica", "žehlička", "tričko", "mikina", "nohavice", "hračka",
)
_KAUFLAND_MIXED_CATEGORIES = ("Aktuálna ponuka", "Polovičné ceny")
_KAUFLAND_FOOD_WORDS = (
    "ryža", "cestovin", "múka", "cukor", "soľ", "olej", "ocot", "korenie",
    "mäso", "kurac", "morčac", "bravč", "hovädz", "šunka", "saláma", "klobása",
    "párky", "slanina", "ryba", "losos", "tuniak", "sardink", "vajc",
    "mlie", "syr", "jogurt", "smotan", "tvaroh", "maslo", "kefír", "puding",
    "chlieb", "pečivo", "rožok", "žemľa", "vianočka", "croissant", "tortilla",
    "paradaj", "paprik", "zemiak", "cibuľ", "cesnak", "mrkv", "cuketa",
    "brokolic", "karfiol", "uhork", "kapust", "zeler", "špenát", "šalát",
    "jabl", "hrušk", "banán", "hrozno", "citrón", "pomaranč", "mandarín",
    "nektár", "brosky", "slivk", "melón", "avokádo", "čučoried", "malin",
    "jahod", "mango", "ananás", "kiwi", "strukovin", "fazuľ", "šošovic",
    "cícer", "konzerv", "kečup", "horčic", "majonéz", "omáčk", "polievk",
    "džem", "med", "káva", "čaj", "kakao", "čokolád", "sušien", "oblátk",
    "cukrík", "dezert", "koláč", "minerálna voda", "džús", "nápoj",
)


def _kaufland_offer_template(page_html):
    decoder = json.JSONDecoder()
    assignment = re.compile(r"window\.SSR\['[^']+'\]\s*=\s*")
    for match in assignment.finditer(page_html or ""):
        try:
            payload, _ = decoder.raw_decode(page_html, match.end())
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("component") == "OfferTemplate":
            return payload
    raise ValueError("oficiálna stránka Kauflandu nemá čitateľné dáta ponúk")


def _decimal_price(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        match = re.search(r"\d+(?:[.,]\d+)?", value.replace(" ", ""))
        if not match:
            return None
        number = float(match.group(0).replace(",", "."))
    else:
        return None
    return number if number > 0 else None


def _contains_whole_word(text, words):
    return any(
        re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text, re.I)
        for word in words
    )


def _kaufland_is_alcohol(text):
    if re.search(r"(?<!\w)nealkohol", text, re.I):
        return False
    return _contains_whole_word(text, _KAUFLAND_ALCOHOL_WORDS)


def _kaufland_category(display_name, name):
    lowered = name.lower()
    if display_name.startswith(("Mäso", "Čerstvé ryby")) or any(
        word in lowered for word in (
            "mäso", "šunka", "saláma", "klobása", "párky", "držky", "ryba",
            "losos", "tuniak", "kurča", "kuracie", "morčacie", "bravčové",
            "hovädzie",
        )
    ):
        return "maso"
    if display_name.startswith("Čerstvé ovocie a zelenina"):
        fruits = (
            "jabl", "hrušk", "banán", "hrozno", "citrón", "pomaranč",
            "mandarín", "nektár", "brosky", "slivk", "melón", "avokádo",
            "čučoried", "malin", "jahod", "mango", "ananás", "kiwi",
        )
        return "ovocie" if any(word in lowered for word in fruits) else "zelenina"
    if any(word in lowered for word in (
        "jabl", "hrušk", "banán", "hrozno", "citrón", "pomaranč", "mandarín",
        "nektár", "brosky", "slivk", "melón", "avokádo", "čučoried", "malin",
        "jahod", "mango", "ananás", "kiwi",
    )):
        return "ovocie"
    if any(word in lowered for word in (
        "paradaj", "paprik", "zemiak", "cibuľ", "cesnak", "mrkv", "cuketa",
        "brokolic", "karfiol", "uhork", "kapust", "zeler", "špenát", "šalát",
    )):
        return "zelenina"
    if display_name.startswith("Pečivo") or any(
        word in lowered for word in ("chlieb", "pečivo", "rožok", "žemľa", "vianočka")
    ):
        return "pecivo"
    if display_name.startswith("Čerstvé výrobky") or any(
        word in lowered for word in (
            "mlieko", "syr", "jogurt", "smotana", "tvaroh", "maslo", "kefír",
            "nátierka", "puding",
        )
    ):
        dairy = ("mlie", "syr", "jogurt", "smotan", "tvaroh", "maslo", "kefír")
        return "mliecne" if any(word in lowered for word in dairy) else "ine"
    if display_name.startswith(("Trvanlivé", "Káva")):
        return "trvanlive"
    return "ine"


def _kaufland_offer_name(item):
    parts = [
        str(value).strip()
        for value in (item.get("title"), item.get("subtitle"))
        if str(value or "").strip()
    ]
    if not parts:
        detail_lines = [
            line.strip()
            for line in str(item.get("detailDescription") or "").splitlines()
            if line.strip() and line.strip() != "."
        ]
        useful = [
            line for line in detail_lines
            if line.lower() != "rôzne druhy"
            and not re.fullmatch(r"\d+(?:[.,]\d+)?\s*(?:g|kg|ml|l|ks)", line, re.I)
        ]
        parts = useful[:2]
    if not parts:
        parts = [
            line.strip()
            for line in str(item.get("detailTitle") or "").splitlines()
            if line.strip() and not line.lower().startswith("cena s kaufland")
        ][:2]
    return " ".join(parts)


def _kaufland_unit(raw_unit):
    value = str(raw_unit or "").lower()
    if re.search(r"(?:^|\s)1\s*kg(?:\s|$)", value):
        return "kg"
    if re.search(r"(?:^|\s)1\s*l(?:\s|$)", value):
        return "l"
    if "kus" in value and not re.search(r"\d+\s*x\s*", value):
        return "ks"
    return "balenie"


# Koľko dní dopredu smie Kaufland pripraviť už zverejnený budúci leták, keď
# dnes neplatí žiadny (sviatočná medzera medzi dvoma letákmi).
KAUFLAND_UPCOMING_PRESTAGE_DAYS = 3


def official_kaufland_offers(today=None, *, upcoming_within_days=None):
    """Čítaj cenové fakty priamo z verejného Kaufland OfferTemplate bez AI.

    upcoming_within_days > 0: keď dnes neplatí žiadna ponuka (napr.
    sviatočná medzera 1. 1. 2027 medzi letákom do 31. 12. a letákom od
    2. 1.), vráť najbližší už zverejnený budúci leták, ktorý začne najneskôr
    o upcoming_within_days dní. Platnosť ponúk sa nemení, takže sa
    zobrazia až v deň, keď začnú platiť.
    """
    today = today or business_day()
    if upcoming_within_days is None:
        upcoming_within_days = KAUFLAND_UPCOMING_PRESTAGE_DAYS
    response = requests.get(KAUFLAND_OFFERS_URL, headers=H, timeout=45)
    content_type = str(response.headers.get("content-type", "")).lower()
    if response.status_code != 200 or "text/html" not in content_type:
        raise ValueError(
            f"oficiálny Kaufland zdroj vrátil HTTP {response.status_code}"
        )
    payload = _kaufland_offer_template(response.text)
    try:
        cycles = payload["props"]["offerData"]["cycles"]
    except (KeyError, TypeError) as exc:
        raise ValueError("oficiálny Kaufland zdroj nemá zoznam kampaní") from exc

    candidates = []
    upcoming = []
    for cycle in cycles if isinstance(cycles, list) else []:
        categories = cycle.get("categories", []) if isinstance(cycle, dict) else []
        for category in categories:
            if not isinstance(category, dict):
                continue
            display_name = str(category.get("displayName") or "")
            if not display_name.startswith(_KAUFLAND_FOOD_CATEGORIES):
                continue
            for item in category.get("offers", []):
                if not isinstance(item, dict):
                    continue
                valid_from = item.get("dateFrom")
                valid_to = item.get("dateTo")
                try:
                    start = datetime.date.fromisoformat(valid_from)
                    end = datetime.date.fromisoformat(valid_to)
                except (TypeError, ValueError):
                    continue
                if (end - start).days + 1 > MAX_FLYER_VALIDITY_DAYS:
                    continue
                if start <= today <= end:
                    candidates.append((display_name, item, valid_from, valid_to))
                elif (
                    upcoming_within_days > 0
                    and today < start
                    <= today + datetime.timedelta(days=upcoming_within_days)
                ):
                    upcoming.append((display_name, item, valid_from, valid_to))
    if not candidates and upcoming:
        nearest = min(entry[2] for entry in upcoming)
        candidates = [entry for entry in upcoming if entry[2] == nearest]
        log(
            f"[INFO] kaufland: dnes neplatí žiadna ponuka — pripravujem "
            f"najbližší zverejnený leták od {nearest}"
        )
    if not candidates:
        raise ValueError("oficiálny Kaufland zdroj nemá dnešné potravinové ponuky")

    offers, seen = [], set()
    for display_name, item, start, end in candidates:
        raw_name = _kaufland_offer_name(item)
        raw_unit = str(item.get("unit") or "").strip()
        if raw_unit and raw_unit.lower() not in raw_name.lower():
            raw_name = f"{raw_name} {raw_unit}".strip()
        plant_text = " ".join(
            (raw_name, str(item.get("detailDescription") or ""))
        ).lower()
        if (
            not raw_name
            or (
                display_name.startswith(_KAUFLAND_MIXED_CATEGORIES)
                and not any(word in plant_text for word in _KAUFLAND_FOOD_WORDS)
            )
            or any(word in plant_text for word in _KAUFLAND_PLANT_WORDS)
            or _kaufland_is_alcohol(plant_text)
            or _contains_whole_word(plant_text, _KAUFLAND_NONFOOD_WORDS)
        ):
            continue

        price = _decimal_price(item.get("price"))
        original = _decimal_price(item.get("formattedOldPrice"))
        discount = _decimal_price(item.get("discount"))
        card_price = _decimal_price(item.get("loyaltyFormattedPrice"))
        card_discount = _decimal_price(item.get("loyaltyDiscount"))
        if price is None or original is None or original < price:
            continue
        if not discount and not card_discount:
            continue
        if card_price is None or card_price >= price:
            card_price = card_discount = None

        detail = str(item.get("detailDescription") or "")
        minimum_match = re.search(r"nad\s*(\d+(?:[.,]\d+)?)\s*€", detail, re.I)
        minimum = (
            float(minimum_match.group(1).replace(",", "."))
            if card_price is not None and minimum_match else None
        )
        identity = item.get("offerId") or (raw_name, raw_unit, price, card_price)
        if identity in seen:
            continue
        seen.add(identity)
        offer = {
            "obchod": "Kaufland",
            "nazov": raw_name[:120],
            "kategoria": _kaufland_category(display_name, raw_name),
            "cena": price,
            "povodna": original,
            "zlava": f"-{int(round(discount))} %" if discount else None,
            "jednotka": _kaufland_unit(raw_unit),
            "cena_s_kartou": card_price,
            "zlava_s_kartou": (
                f"-{int(round(card_discount))} %" if card_discount else None
            ),
            "vernostny_program": "Kaufland Card" if card_price else None,
            "minimalny_nakup": minimum,
            "podmienka_s_kartou": (
                f"Nákup aspoň za {minimum:g} €" if minimum is not None else None
            ),
            "source_url": KAUFLAND_OFFERS_URL,
            "source_page": 1,
            "valid_from": start,
            "valid_to": end,
        }
        try:
            validate_offer(offer)
            _validate_discount_arithmetic(offer)
        except ValueError as exc:
            log(
                f"[WARN] kaufland: oficiálnu položku {raw_name[:40]} "
                f"vynechávam ({exc})"
            )
            continue
        offers.append(offer)
    if not offers:
        raise ValueError("oficiálny Kaufland zdroj nevrátil overiteľné akciové ceny")
    log(f"[INFO] kaufland: oficiálny zdroj, {len(offers)} akcií bez AI")
    return offers


def _mletaky_declared_page_counts(page_html, store):
    """Map CDN flyer base URLs to page counts declared by mLetaky cards.

    The listing is streamed as escaped Next.js data.  Each card contains the
    first CDN image and, later in the same card, its declared page count.  We
    deliberately bind the count to that card instead of treating every valid
    URL as an equivalent flyer: Lidl publishes the national weekly flyer next
    to tiny city/selected-store inserts with identical dates.
    """
    normalized = (page_html or "").replace('\\"', '"')
    image_pattern = re.compile(
        r'(https?://app\.mletaky\.sk/\d{6}_\d{6}_'
        + re.escape(store) + r'_[a-z0-9]+)/image00\.webp'
    )
    matches = list(image_pattern.finditer(normalized))
    counts = {}
    for index, match in enumerate(matches):
        source_url = match.group(1)
        if source_url in counts:
            continue
        end = len(normalized)
        for following in matches[index + 1:]:
            if following.group(1) != source_url:
                end = following.start()
                break
        card = normalized[match.end():end]
        page_count = re.search(
            r'card-description[^"\r\n]*"\s*,\s*"children"\s*:\s*(\d+)',
            card,
        )
        if page_count:
            counts[source_url] = int(page_count.group(1))
    return counts


def mletaky_candidates(store, today=None):
    today = today or business_day()
    html_ = requests.get(f"https://mletaky.sk/obchody/{store}", headers=H, timeout=20).text
    cands = set(re.findall(r'https?://app\.mletaky\.sk/(\d{6})_(\d{6})_'
                           + store + r'_([a-z0-9]+)', html_))
    page_counts = _mletaky_declared_page_counts(html_, store)
    current = []
    for vto, vfrom, h in cands:
        try:
            d_from = datetime.datetime.strptime(vfrom, "%y%m%d").date()
            d_to = datetime.datetime.strptime(vto, "%y%m%d").date()
        except ValueError:
            continue
        if d_from > d_to:
            continue
        # Nestačí, že leták začal — musí aj STÁLE platiť. Najneskôr začatý
        # leták môže byť už skončený a jeho ceny by sa ticho zahodili.
        if not flyer_is_current(d_from.isoformat(), d_to.isoformat(), today):
            continue
        source_url = f"https://app.mletaky.sk/{vto}_{vfrom}_{store}_{h}"
        candidate = {
            "source_url": source_url,
            "collector_kind": "mletaky-aggregator",
            "valid_from": d_from.isoformat(),
            "valid_to": d_to.isoformat(),
            "_duration": (d_to - d_from).days + 1,
            "_start": d_from.toordinal(),
        }
        if source_url in page_counts:
            candidate["declared_pages"] = page_counts[source_url]
        current.append(candidate)

    # Hlavný potravinový leták má bežne 5–14 dní (cez sviatky aj dlhšie než
    # presný týždeň). Krátke 4-dňové lokálne/víkendové vložky preto nemajú
    # prednosť iba preto, že začali neskôr. Medzi hlavnými kandidátmi rozhoduje
    # blízkosť siedmim dňom, deklarovaný počet strán a potom novší začiatok.
    current.sort(key=lambda item: (
        0 if 5 <= item["_duration"] <= 14 else 1,
        abs(item["_duration"] - 7),
        -item.get("declared_pages", 0),
        -item["_start"],
        item["source_url"],
    ))
    for candidate in current:
        candidate.pop("_duration")
        candidate.pop("_start")
    return current


def mletaky_base(store, today=None):
    candidates = mletaky_candidates(store, today)
    return candidates[0] if candidates else None


def page_exists(url):
    try:
        r = requests.get(url, headers=H, timeout=25, stream=True, allow_redirects=False)
        ok = r.status_code == 200 and r.headers.get("content-type", "").startswith("image")
        marker = hashlib.sha256(r.content).hexdigest() if ok else None
        r.close()
        return marker
    except Exception:
        return None


def _page_marker(marker, url):
    return url if marker is True else marker


def _manifest(source, page_rows):
    collector_kind = source.get("collector_kind")
    if collector_kind is None:
        collector_kind = source_policy.collector_kind_for_url(source.get("source_url"))
    manifest = {
        "source_url": source["source_url"],
        "collector_kind": collector_kind,
        "valid_from": source["valid_from"],
        "valid_to": source["valid_to"],
        "pages": page_rows,
    }
    if source.get("declared_pages"):
        manifest["declared_pages"] = source["declared_pages"]
    return manifest


def _usable_flyer(store, source, meta, today):
    """Zahoď leták, ktorý dnes neplatí — jeho ceny by sa aj tak ticho zahodili."""
    if not meta:
        return None
    if not flyer_is_current(meta["valid_from"], meta["valid_to"], today):
        log(f"[WARN] {store}: {source} leták dnes neplatí "
            f"({meta['valid_from']} – {meta['valid_to']}) — preskakujem")
        return None
    return meta


def discover_pages(store, page_urls, start):
    """Prejdi strany letáka po sebe a preklen malé diery na CDN.

    Jedna chýbajúca strana na CDN nesmie ukončiť celý leták — 48-stranový
    leták sa inak prečíta ako 8-stranový a nikto sa to nedozvie.
    """
    pages, page_rows, seen, misses, gaps, n = [], [], set(), 0, [], start
    while n < start + MAX_PAGES:
        thumb, full = page_urls(n)
        probe = thumb or full
        marker = page_exists(probe)
        if marker:
            marker = _page_marker(marker, probe)
            if marker in seen:
                break                       # zdroj opakuje stranu → koniec letáka
            seen.add(marker)
            pages.append((thumb, full))
            page_rows.append({
                "source_page": n - start + 1,
                "thumbnail_url": thumb,
                "image_url": full,
            })
            if misses:
                gaps.append(n - start + 1)
            misses = 0
        else:
            # Kým sme nenašli ani jednu stranu, dve chyby znamenajú, že leták
            # tam nie je. Potom už preklenujeme diery.
            misses += 1
            if misses >= (PAGE_GAP_TOLERANCE if pages else 2):
                break
        n += 1
    if gaps:
        log(f"[WARN] {store}: preklenuté chýbajúce strany pred {gaps} — CDN má diery")
    if pages and len(pages) < MIN_PLAUSIBLE_PAGES:
        log(f"[WARN] {store}: leták má len {len(pages)} strán — "
            f"to je nepravdepodobne málo, zdroj môže byť neúplný")
    return pages, page_rows


def store_pages(store, today=None):
    """Return all sequential pages plus their exact finite-validity manifest."""
    today = today or business_day()
    if store == "lidl":
        try:
            pages, manifest = official_lidl_pages(today=today)
            log(f"[INFO] {store}: oficiálny leták má {len(pages)} strán")
            return pages, manifest
        except (ManifestPreparationError, TransientCollectionError):
            raise
        except Exception as e:
            if _production_environment() and _is_transient_error(e):
                raise TransientCollectionError(
                    f"{store}: oficiálny leták je dočasne nedostupný "
                    f"({type(e).__name__})"
                ) from None
            log(f"[WARN] {store}: oficiálny leták odmietnutý ({e})")
        if _production_environment():
            # Agregátor nie je pre Lidl schválený zdroj, takže by bol aj tak
            # odmietnutý — len by zakryl skutočnú príčinu zlyhania.
            log("[WARN] lidl: produkcia nepoužije agregátor namiesto oficiálneho letáku")
            return [], None
    if store == "tesco":
        try:
            pages, manifest = official_tesco_pages(today=today, leaflet_format="HM")
            log(f"[INFO] {store}: oficiálny leták má {len(pages)} strán")
            return pages, manifest
        except (ManifestPreparationError, TransientCollectionError):
            raise
        except Exception as e:
            if _production_environment() and _is_transient_error(e):
                raise TransientCollectionError(
                    f"{store}: oficiálny leták je dočasne nedostupný "
                    f"({type(e).__name__})"
                ) from None
            log(f"[WARN] {store}: oficiálny leták odmietnutý ({e})")
        if _production_environment():
            log("[WARN] tesco: produkcia nepoužije agregátor namiesto oficiálneho bridge")
            return [], None
    try:
        meta = kupino_meta(store)
    except Exception as e:
        log(f"[WARN] {store}: kupino leták odmietnutý ({e})")
        meta = None
    meta = _usable_flyer(store, "kupino", meta, today)
    if meta:
        lid, name = meta["flyer_id"], meta["image_name"]
        pages, page_rows = discover_pages(
            store,
            lambda n: (f"https://img.kupino.sk/letaky/{lid}/thumbs/{name}-{n}_320.jpg",
                       f"https://img.kupino.sk/letaky/{lid}/{name}-{n}.jpg"),
            start=1,
        )
        if pages:
            return pages, _manifest(meta, page_rows)
    try:
        base = mletaky_base(store, today)
    except Exception as e:
        log(f"[WARN] {store}: mletaky zlyhalo ({e})")
        base = None
    base = _usable_flyer(store, "mletaky", base, today)
    if base:
        pages, page_rows = discover_pages(
            store,
            lambda n: (None, f"{base['source_url']}/image{n:02d}.webp"),
            start=0,
        )
        declared_pages = base.get("declared_pages")
        if pages and declared_pages and len(pages) < declared_pages:
            log(f"[WARN] {store}: zdroj deklaruje {declared_pages} strán, "
                f"ale dostupných je len {len(pages)} — neúplný leták odmietam")
            pages, page_rows = [], []
        if pages:
            return pages, _manifest(base, page_rows)
    log(f"[WARN] {store}: žiadny leták s dôveryhodnou platnosťou — obchod preskakujem")
    return [], None


_IMAGE_SIGNATURES = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a")
_TRANSIENT_HTTP_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 529})


class SourcePageDenied(Exception):
    """Zdroj jednu stranu trvalo odmieta (CDN vráti „Access Denied“)."""


def _looks_like_access_denied(content):
    head = (content or b"")[:4096]
    return b"<TITLE>Access Denied</TITLE>" in head or b"<H1>Access Denied</H1>" in head


def _looks_like_image(content):
    if not content:
        return False
    if content.startswith(_IMAGE_SIGNATURES):
        return True
    return content[:4] == b"RIFF" and content[8:12] == b"WEBP"


def get_image_bytes(url, *, headers=None, allow_redirects=True, strict=False):
    """Stiahni obrázok; `strict` odlíši dočasný výpadok od chýbajúcej strany.

    Bez `strict` sa každá chyba javí ako chýbajúca strana (None) — to potrebuje
    sondovanie počtu strán. So `strict` sieťová chyba, 429/5xx alebo odpoveď,
    ktorá nie je obrázok, vyhodí TransientCollectionError: zdroj je dočasne
    pokazený, nie leták.
    """
    try:
        response = requests.get(
            url,
            headers=headers or H,
            timeout=45,
            allow_redirects=allow_redirects,
        )
    except requests.RequestException as exc:
        if strict:
            raise TransientCollectionError(
                f"zdroj strany je dočasne nedostupný ({type(exc).__name__})"
            ) from None
        raise
    if strict and response.status_code in _TRANSIENT_HTTP_STATUSES:
        raise TransientCollectionError(
            f"zdroj strany je dočasne nedostupný (HTTP {response.status_code})"
        )
    if response.status_code != 200:
        return None
    if strict and not _looks_like_image(response.content):
        if _looks_like_access_denied(response.content):
            # 10. 10.: Tesco CDN odmietal jedinú stranu letáku opakovane a
            # rovnako. To nie je výpadok, ktorý prejde ďalším pokusom.
            raise SourcePageDenied("zdroj stranu odmietol (Access Denied)")
        raise TransientCollectionError("zdroj strany nevrátil obrázok")
    return response.content


def image_bytes_b64(content, max_px):
    from PIL import Image
    if not content:
        return None
    im = Image.open(BytesIO(content)).convert("RGB")
    w, h = im.size
    s = min(1.0, max_px / max(w, h))
    if s < 1.0:
        im = im.resize((int(w * s), int(h * s)), Image.LANCZOS)
    buf = BytesIO()
    im.save(buf, format="JPEG", quality=82)
    return base64.standard_b64encode(buf.getvalue()).decode()


def get_b64(url, max_px):
    return image_bytes_b64(get_image_bytes(url), max_px)


def _download_official_tesco_page(url, *, strict=False):
    config = _tesco_bridge_config()
    if config and _safe_tesco_bridge_media_url(url, config[0]):
        return get_image_bytes(
            url,
            headers={
                **H,
                "Accept": "image/jpeg",
                "X-Uvarsi-Bridge-Token": config[1],
            },
            allow_redirects=False,
            strict=strict,
        )
    return get_image_bytes(url, strict=strict)


def img_block(b):
    return {"type": "image", "source": {
        "type": "base64", "media_type": "image/jpeg", "data": b}}


def validate_flyer_manifest(pages, manifest, *, store):
    if not pages or not isinstance(manifest, dict):
        raise ValueError("leták nemá úplný manifest")
    if len(pages) > MAX_MANIFEST_PAGES:
        raise ValueError(f"manifest môže mať najviac {MAX_MANIFEST_PAGES} strán")
    declared_pages = manifest.get("declared_pages")
    if declared_pages is not None and (
        isinstance(declared_pages, bool)
        or not isinstance(declared_pages, int)
        or declared_pages != len(pages)
        or declared_pages < 1
        or declared_pages > MAX_MANIFEST_PAGES
    ):
        raise ValueError(
            f"manifest má neplatný deklarovaný počet; maximum je {MAX_MANIFEST_PAGES} strán"
        )
    source_url = manifest.get("source_url")
    if not isinstance(source_url, str) or not source_url or source_url != source_url.strip():
        raise ValueError("manifest nemá presnú URL zdroja")
    parsed_url = urlparse(source_url)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        raise ValueError("manifest nemá presnú URL zdroja")
    collector_kind = manifest.get("collector_kind")
    derived_kind = source_policy.collector_kind_for_url(source_url)
    if (
        not isinstance(collector_kind, str)
        or collector_kind != derived_kind
        or not source_policy.known_source(store, collector_kind)
    ):
        raise ValueError("manifest nemá dôveryhodný typ zdroja")

    if store == "tesco" and collector_kind == "official-tesco-viewer":
        if (
            isinstance(declared_pages, bool)
            or not isinstance(declared_pages, int)
            or declared_pages < MIN_PLAUSIBLE_PAGES
            or declared_pages > TESCO_MAX_MANIFEST_PAGES
        ):
            raise ValueError(
                "oficiálny Tesco manifest musí mať deklarovaný počet "
                f"{MIN_PLAUSIBLE_PAGES}..{TESCO_MAX_MANIFEST_PAGES} strán"
            )
        leaflet_format = manifest.get("leaflet_format")
        expected = {
            "HM": ("Tesco hypermarket", "/hypermarkety/"),
            "SM": ("Tesco supermarket", "/supermarkety/"),
        }.get(leaflet_format)
        if expected is None:
            raise ValueError("oficiálny Tesco manifest má neplatný formát letáku")
        expected_label, expected_path = expected
        if manifest.get("store_label") != expected_label:
            raise ValueError("oficiálny Tesco manifest má neplatné označenie predajne")
        if expected_path not in parsed_url.path:
            raise ValueError("formát Tesco letáku nesedí so zdrojovou URL")

    valid_from = manifest.get("valid_from")
    valid_to = manifest.get("valid_to")
    try:
        from_date = datetime.date.fromisoformat(valid_from)
        to_date = datetime.date.fromisoformat(valid_to)
    except (TypeError, ValueError) as exc:
        raise ValueError("manifest nemá čitateľnú konečnú platnosť") from exc
    if valid_from != from_date.isoformat() or valid_to != to_date.isoformat() or from_date > to_date:
        raise ValueError("manifest nemá čitateľnú konečnú platnosť")

    page_rows = manifest.get("pages")
    if not isinstance(page_rows, list) or len(page_rows) != len(pages):
        raise ValueError("manifest nepokrýva všetky strany")
    seen = set()
    for page, urls in zip(page_rows, pages):
        source_page = page.get("source_page") if isinstance(page, dict) else None
        if isinstance(source_page, bool) or not isinstance(source_page, int) or source_page <= 0:
            raise ValueError("manifest má neplatné číslo strany")
        if source_page in seen:
            raise ValueError("manifest opakuje číslo strany")
        if page.get("thumbnail_url") != urls[0] or page.get("image_url") != urls[1]:
            raise ValueError("manifest nesedí so zdrojovými obrázkami")
        seen.add(source_page)
    return {page["source_page"]: page for page in page_rows}


def batches(items, size):
    for start in range(0, len(items), size):
        yield items[start:start + size]


# ---------------------------------------------------------------- Claude
SCAN_OUTPUT_SCHEMA = {
    "type": "array",
    "items": {"type": "integer"},
}
EXTRACT_OUTPUT_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "source_page": {"type": "integer"},
            "nazov": {"type": "string"},
            "kategoria": {
                "type": "string",
                "enum": ["maso", "zelenina", "ovocie", "mliecne", "trvanlive", "pecivo", "ine"],
            },
            "cena": {"type": "number"},
            "povodna": {"anyOf": [{"type": "number"}, {"type": "null"}]},
            "zlava": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "jednotka": {
                "type": "string",
                "enum": ["kg", "ks", "l", "balenie"],
            },
            "cena_s_kartou": {"anyOf": [{"type": "number"}, {"type": "null"}]},
            "zlava_s_kartou": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "vernostny_program": {
                "anyOf": [
                    {"type": "string", "enum": ["Kaufland Card", "Clubcard", "Lidl Plus"]},
                    {"type": "null"},
                ]
            },
            "minimalny_nakup": {"anyOf": [{"type": "number"}, {"type": "null"}]},
            "podmienka_s_kartou": {
                "anyOf": [
                    {"type": "string", "description": "Najviac 160 znakov."},
                    {"type": "null"},
                ]
            },
        },
        "required": [
            "source_page", "nazov", "kategoria", "cena",
            "povodna", "zlava", "jednotka",
            "cena_s_kartou", "zlava_s_kartou", "vernostny_program", "minimalny_nakup",
            "podmienka_s_kartou",
        ],
        "additionalProperties": False,
    },
}


def _schema_pre_ulohu(task):
    # Sken aj čítanie môžu bežať tým istým modelom, schéma preto patrí úlohe.
    return SCAN_OUTPUT_SCHEMA if task == "scan" else EXTRACT_OUTPUT_SCHEMA


def _parse_json_response(text):
    """Read strict JSON and tolerate wrappers from an older SDK fallback.

    Structured outputs should make the first ``json.loads`` succeed. The raw
    decoder is a backwards-compatible safety net for an SDK that rejected the
    format parameter and a model that surrounded otherwise valid JSON with a
    short sentence or a Markdown fence.
    """
    cleaned = text.strip().lstrip("\ufeff")
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as original:
        decoder = json.JSONDecoder()
        for index, char in enumerate(cleaned):
            if char not in "[{":
                continue
            try:
                value, _end = decoder.raw_decode(cleaned[index:])
            except json.JSONDecodeError:
                continue
            return value
        raise original


def claude_json(client, model, content, max_tokens, effort=None, *,
                task="read", thinking=None, schema=None):
    output_config = {
        "format": {
            "type": "json_schema",
            "schema": schema or _schema_pre_ulohu(task),
        }
    }
    if effort:
        output_config["effort"] = effort
    extra = {"thinking": thinking} if thinking else {}
    try:
        msg = client.messages.create(model=model, max_tokens=max_tokens,
                                     messages=[{"role": "user", "content": content}],
                                     output_config=output_config, **extra)
    except TypeError:
        # Starší SDK nepozná `output_config`. Nezastavíme celý týždenný zber;
        # odpoveď ešte prísne parsujeme a ďalej kontrolujeme proti letáku.
        msg = client.messages.create(model=model, max_tokens=max_tokens,
                                     messages=[{"role": "user", "content": content}],
                                     **extra)
    stop_reason = getattr(msg, "stop_reason", None)
    if stop_reason == "max_tokens":
        raise ValueError("odseknuté na max_tokens")
    if stop_reason == "refusal":
        # Haiku 5.5 nemá serverový fallback pri odmietnutí; dávku berieme ako
        # neistú, takže čítanie ju overí záložným modelom.
        raise ValueError("model odpoveď odmietol")
    txt = "".join(b.text for b in msg.content
                  if getattr(b, "type", None) == "text").strip()
    txt = re.sub(r"^```(?:json)?|```$", "", txt, flags=re.M).strip()
    return _parse_json_response(txt)


def _run_spent(con, cost_marker, purpose):
    """Či tento beh zaúčtoval aspoň jedno platené volanie."""
    return bool(con.execute(
        "SELECT EXISTS(SELECT 1 FROM naklady WHERE id>? AND ucel=?)",
        (int(cost_marker or 0), purpose),
    ).fetchone()[0])


def guarded_client(con, client, purpose="zber_letakov"):
    """Guard collector calls without consuming capacity reserved by queued plans."""
    return naklady.strazeny_klient(
        con,
        client,
        purpose,
        rezervovane_eur=lambda: plan_jobs.active_reservations_eur(con),
    )


class _LeaseRenewingMessages:
    def __init__(self, messages, renew):
        self._messages = messages
        self._renew = renew

    def create(self, **kwargs):
        if not self._renew():
            raise CollectionLeaseLost("collection lease was lost before model request")
        response = self._messages.create(**kwargs)
        if not self._renew():
            raise CollectionLeaseLost("collection lease was lost after model request")
        return response


class _LeaseRenewingClient:
    def __init__(self, client, renew):
        self.messages = _LeaseRenewingMessages(client.messages, renew)


def lease_renewing_client(con, client, week, store, owner, source_fingerprint):
    """Renew a bounded lease around every paid request."""
    return _LeaseRenewingClient(
        client,
        lambda: renew_store_claim(
            con, week, store, owner, source_fingerprint
        ),
    )


SCAN_PROMPT = """Toto sú náhľady strán letáku. Pri každej je číslo. Vráť IBA JSON zoznam \
čísel strán, ktoré obsahujú POTRAVINY (mäso, hydina, ryby, zelenina, ovocie, mliečne, \
syry, vajcia, pečivo, ryža, cestoviny, múka, oleje, strukoviny, konzervy).
PRIORITA: strany s ČERSTVOU ZELENINOU, OVOCÍM a MÄSOM zaraď VŽDY — sú najdôležitejšie \
(spoznáš ich podľa fotiek surovín: paprika, paradajky, zemiaky, cibuľa, jablká, banány, \
kuracie, bravčové). Tieto strany často nemajú percentá, len veľkú cenu — aj tak ich zaraď.
Vynechaj drogériu, kozmetiku, textil, hračky, elektroniku, domácnosť, záhradu, nábytok. \
Formát: [1,2,5,6]"""

EXTRACT_PROMPT = """Toto sú potravinové strany letáku obchodu {store}. Vypíš VŠETKY \
potraviny s uvedenou cenou, ktoré na stranách vidíš. Vráť IBA čistý JSON pole:
[{{"source_page":12,"nazov":"Bravčové plecko","kategoria":"maso","cena":2.15,"povodna":4.49,"zlava":"−52 %","jednotka":"kg","cena_s_kartou":null,"zlava_s_kartou":null,"vernostny_program":null,"minimalny_nakup":null,"podmienka_s_kartou":null}}]
Pravidlá:
- source_page = presné číslo označené pri obrázku; každá položka ho MUSÍ zopakovať
- kategoria: jedno z maso|zelenina|ovocie|mliecne|trvanlive|pecivo|ine
- cena = najnižšia cena dostupná KAŽDÉMU bez karty, aplikácie, kupónu a bez podmienky minimálneho nákupu. Ak je zľavnená iba cena s kartou, do cena daj bežnú cenu dostupnú bez karty.
- povodna = pôvodná prečiarknutá cena (ak nie je, daj null); zlava patrí výhradne k cene dostupnej každému
- zlava a zlava_s_kartou zapisuj iba ako percento vytlačené v letáku; ak je uvedená iba úspora v eurách, daj null
- cena_s_kartou = nižšia podmienená cena alebo null. Nikdy ňou nenahrádzaj cenu dostupnú každému.
- Ak cena_s_kartou je null, MUSIA byť null aj zlava_s_kartou, vernostny_program, minimalny_nakup a podmienka_s_kartou. Ak pri kartovej akcii nevieš spoľahlivo prečítať bežnú aj kartovú cenu, položku úplne vynechaj.
- vernostny_program: presne Kaufland Card, Clubcard alebo Lidl Plus; inak null
- minimalny_nakup = minimálna celková hodnota nákupu pre cenu s kartou (napr. 20.0) alebo null
- zlava_s_kartou = percento patriace k cene s kartou alebo null
- podmienka_s_kartou = iba ďalšia podmienka, ktorú ostatné polia nevystihujú, napr. "aktivuj kupón v aplikácii" alebo "kúp aspoň 2 kusy"; inak null
- Lidl: cena s Lidl Plus je vytlačená v žltom poli „S Lidl Plus“ (často s percentom). Tú zapíš do cena_s_kartou a percento do zlava_s_kartou; do cena daj vyššiu cenu, ktorú zaplatí každý bez aplikácie.
- jednotka: kg|ks|l|balenie
- nazov krátky (max 30 znakov), slovenčina s diakritikou

DÔLEŽITÉ — nevynechaj čerstvé:
- ZELENINU a OVOCIE zapíš VŽDY, keď majú cenu, aj keď pri nich NIE JE percento zľavy \
(paprika, paradajky, uhorky, zemiaky, cibuľa, mrkva, kaleráb, jablká, banány, hrozno…). \
Sú to najdôležitejšie suroviny na varenie.
- To isté platí pre MÄSO a HYDINU s cenou bez percenta.
- Ak sú na strane rôzne druhy (napr. "jablká, hrušky"), zapíš ich ako samostatné položky.

- IBA potraviny. Žiadna drogéria, alkohol, krmivo, nepotravinový tovar.
- Ceny musia presne sedieť s letákom. Radšej položku vynechaj, než uhádni cenu."""


HINTS_PROMPT = """Pri niektorých stranách sú aj podklady priamo od obchodu (popis \
strany, text z oficiálneho PDF letáku alebo zoznam produktov). Použi ich na presné \
názvy, gramáže a na kontrolu cien. Rozhoduje však to, čo vidíš na obrázku strany: \
nevypisuj produkt, ktorý na obrázku nie je, a ak sa cena v podkladoch a na obrázku \
líši, použi cenu z obrázka."""


_PERCENT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*%")
_DISCOUNT_TOLERANCE_PERCENTAGE_POINTS = 2.0


def _validate_discount_arithmetic(offer):
    """Odhaľ prečítanú cifru, ktorá odporuje percentu vytlačenému v letáku.

    Letáky percentá zaokrúhľujú na celé body, preto tolerujeme dva percentuálne
    body. Chybu typu 0,07 € namiesto 1,69 € však takáto kontrola bezpečne
    odmietne ešte pred zápisom do databázy.
    """
    original = offer.get("povodna")
    if original is None:
        return
    for price_field, discount_field in (
        ("cena", "zlava"),
        ("cena_s_kartou", "zlava_s_kartou"),
    ):
        price = offer.get(price_field)
        discount = offer.get(discount_field)
        if price is None or discount in (None, ""):
            continue
        match = _PERCENT_RE.search(str(discount))
        if match is None:
            raise ValueError(f"{discount_field} nemá čitateľné percento")
        printed = float(match.group(1).replace(",", "."))
        calculated = (1.0 - float(price) / float(original)) * 100.0
        if abs(calculated - printed) > _DISCOUNT_TOLERANCE_PERCENTAGE_POINTS:
            raise ValueError(
                f"{price_field} nezodpovedá {discount_field} a pôvodnej cene"
            )


def _offers_from_extraction(items, *, store, manifest, batch_pages):
    if not isinstance(items, list):
        raise ValueError(f"{store}: extrakcia nevrátila zoznam akcií")
    offers = []
    first_rejection = None
    for item in items:
        try:
            source_page = item.get("source_page") if isinstance(item, dict) else None
            if source_page not in batch_pages:
                raise ValueError(
                    f"{store}: akcia odkazuje na nevybranú zdrojovú stranu"
                )
            offer = {
                "obchod": store.capitalize(),
                "nazov": str(item["nazov"])[:40],
                "kategoria": (item.get("kategoria") or "ine")[:20],
                "cena": float(item["cena"]),
                "povodna": float(item["povodna"]) if item.get("povodna") is not None else None,
                "zlava": item.get("zlava"),
                "jednotka": (item.get("jednotka") or "")[:12],
                "cena_s_kartou": (
                    float(item["cena_s_kartou"])
                    if item.get("cena_s_kartou") is not None else None
                ),
                "zlava_s_kartou": item.get("zlava_s_kartou"),
                "vernostny_program": item.get("vernostny_program"),
                "minimalny_nakup": (
                    float(item["minimalny_nakup"])
                    if item.get("minimalny_nakup") is not None else None
                ),
                "podmienka_s_kartou": (
                    str(item["podmienka_s_kartou"]).strip()
                    if item.get("podmienka_s_kartou") is not None else None
                ),
                "source_url": manifest["source_url"],
                "source_page": source_page,
                "valid_from": manifest["valid_from"],
                "valid_to": manifest["valid_to"],
            }
            if store == "tesco" and manifest.get("collector_kind") == "official-tesco-viewer":
                offer["store_label"] = manifest["store_label"]
            conditional_metadata = (
                offer["zlava_s_kartou"], offer["vernostny_program"],
                offer["minimalny_nakup"], offer["podmienka_s_kartou"],
            )
            if offer["cena_s_kartou"] is None and any(
                value not in (None, "") for value in conditional_metadata
            ):
                # Lidl tlačí cenu s Lidl Plus ako „x.xx“ (ukáže ju iba appka).
                # Bez kartovej ceny je akcia stále platná za cenu pre každého;
                # zahodíme len neúplné kartové údaje, nie celú akciu. Ak však
                # kartové percento sedí na `cena`, model tam možno dal kartovú
                # cenu — takú položku radšej vynecháme.
                card_match = _PERCENT_RE.search(str(offer["zlava_s_kartou"] or ""))
                if card_match and offer["povodna"]:
                    card_percent = float(card_match.group(1).replace(",", "."))
                    implied = (1.0 - offer["cena"] / offer["povodna"]) * 100.0
                    if abs(implied - card_percent) <= _DISCOUNT_TOLERANCE_PERCENTAGE_POINTS:
                        raise ValueError("neúplná vernostná cena")
                offer.update(
                    zlava_s_kartou=None, vernostny_program=None,
                    minimalny_nakup=None, podmienka_s_kartou=None,
                )
            if offer["cena_s_kartou"] is not None:
                # Obchod poznáme z aktuálne spracúvaného letáku. Názov jeho
                # vernostného programu preto nie je údaj, ktorý má model hádať.
                offer["vernostny_program"] = LOYALTY_PROGRAM_BY_STORE[offer["obchod"]]
            validate_offer(offer)
            _validate_discount_arithmetic(offer)
        except (KeyError, TypeError, ValueError) as exc:
            # Vision občas zle prečíta jedinú cenovku. Taká položka nesmie
            # zhodiť všetky ostatné overené ceny na rovnakej strane. Ak po
            # karanténe na strane nič nezostane, kontrola pokrytia nižšie aj
            # tak vynúti druhé čítanie alebo bezpečný pád celého batchu.
            if first_rejection is None:
                first_rejection = exc
            page = item.get("source_page") if isinstance(item, dict) else "?"
            name = item.get("nazov") if isinstance(item, dict) else "neplatná položka"
            log(
                f"[WARN] {store}: vynechávam neoverenú položku "
                f"na strane {page} ({str(name)[:40]}): {exc}"
            )
            continue
        offers.append(offer)
    if not offers and first_rejection is not None:
        raise first_rejection
    return offers


def _missing_offer_pages(offers, batch_pages):
    represented = {offer["source_page"] for offer in offers}
    return set(batch_pages) - represented


def _require_every_page(offers, batch_pages):
    missing = _missing_offer_pages(offers, batch_pages)
    if missing:
        raise ValueError(
            "bez overenej položky zo strán " + ", ".join(map(str, sorted(missing)))
        )
    return offers


def _scan_schema(batch_pages):
    # Enum obmedzí odpoveď iba na čísla strán, ktoré dávka naozaj obsahuje.
    return {
        "type": "array",
        "items": {"type": "integer", "enum": sorted(batch_pages)},
    }


def _scan_food_pages(client, store, content, batch_pages):
    """Vyber potravinové strany jednej dávky náhľadov.

    Haiku občas vráti číslo strany, ktorá v dávke nie je. Jeden taký omyl
    nesmie zhodiť celý obchod: dávku raz zopakujeme a keď je odpoveď stále
    neplatná, zaradíme radšej celú dávku. Čítanie strán bez potravín samo
    preskočí, takže chyba skenu stojí najviac pár volaní navyše.
    """
    problem = None
    for _attempt in range(2):
        try:
            selected = claude_json(
                client, MODEL_SCAN, content, SCAN_TOKENS, effort=SCAN_EFFORT,
                task="scan", thinking=SCAN_THINKING,
                schema=_scan_schema(batch_pages),
            )
        except naklady.KreditVycerpany:
            # Nie je to chyba OBCHODU, ale celého účtu: ďalšie obchody by len
            # zopakovali to isté odmietnutie. Preto ide von nezabalené.
            raise
        except Exception as exc:
            _raise_if_transient(exc, f"{store}: sken strán dočasne zlyhal")
            raise ValueError(
                f"{store}: sken strán zlyhal ({type(exc).__name__}: {exc})"
            ) from exc
        if not isinstance(selected, list):
            raise ValueError(f"{store}: sken nevrátil zoznam strán")
        unknown = [
            page for page in selected
            if isinstance(page, bool) or not isinstance(page, int)
            or page not in batch_pages
        ]
        if not unknown:
            return set(selected)
        problem = unknown
        log(f"[WARN] {store}: sken vrátil neznáme strany {unknown[:5]} — opakujem dávku")
    log(
        f"[WARN] {store}: sken dávky {sorted(batch_pages)} je stále neplatný "
        f"({problem[:5]}) — čítam celú dávku"
    )
    return set(batch_pages)


def _read_offer_batch(client, *, store, manifest, batch_pages, content,
                      content_for=None):
    """Haiku first; Sonnet 5.5 only for what Haiku cannot confirm.

    Strana bez položky (najčastejšie strana bez potravín, ktorú sken zaradil
    radšej navyše) sa najprv prečíta Haiku samostatne. Sonnet 5.5 potom
    overuje iba strany, ktoré ani tak nemajú overenú položku — nie celú dávku.
    """
    fallback_reason = None
    haiku_offers = []
    fallback_pages = list(batch_pages)
    fallback_content = content
    try:
        items = claude_json(
            client, MODEL_READ, content, READ_TOKENS, effort=READ_EFFORT
        )
        offers = _offers_from_extraction(
            items, store=store, manifest=manifest, batch_pages=batch_pages
        )
        missing = _missing_offer_pages(offers, batch_pages)
        if not missing:
            return offers
        haiku_offers = list(offers)
        if content_for is not None:
            retry_pages = sorted(missing)
            try:
                items = claude_json(
                    client, MODEL_READ, content_for(retry_pages), READ_TOKENS,
                    effort=READ_EFFORT,
                )
                haiku_offers.extend(_offers_from_extraction(
                    items, store=store, manifest=manifest, batch_pages=retry_pages
                ))
            except naklady.KreditVycerpany:
                raise
            except Exception as exc:
                _raise_if_transient(exc, f"{store}: čítanie strán dočasne zlyhalo")
            missing = _missing_offer_pages(haiku_offers, batch_pages)
            if not missing:
                return haiku_offers
            fallback_pages = sorted(missing)
            fallback_content = content_for(fallback_pages)
        _require_every_page(haiku_offers, batch_pages)
    except naklady.KreditVycerpany:
        raise
    except Exception as exc:
        # Výpadok API nie je neistota čítania: drahší Sonnet by pri ňom len
        # zbytočne míňal kredit. Beh skončí dočasnou chybou a zopakuje sa.
        _raise_if_transient(exc, f"{store}: čítanie strán dočasne zlyhalo")
        fallback_reason = f"{type(exc).__name__}: {exc}"

    log(
        f"[WARN] {store}: Haiku nepotvrdil strany {list(fallback_pages)} "
        f"({fallback_reason}) — overujem Sonnetom 5.5"
    )
    try:
        items = claude_json(
            client,
            MODEL_READ_FALLBACK,
            fallback_content,
            READ_TOKENS,
            effort=READ_FALLBACK_EFFORT,
        )
        detail_offers = _offers_from_extraction(
            items, store=store, manifest=manifest, batch_pages=fallback_pages
        )
        detail_pages = {offer["source_page"] for offer in detail_offers}
        # Sonnet 5.5 is authoritative for every page it managed to read. Keep an
        # already validated Haiku result only for a page Sonnet 5.5 omitted.
        verified = list(detail_offers)
        verified.extend(
            offer for offer in haiku_offers
            if offer["source_page"] not in detail_pages
        )
        missing = _missing_offer_pages(verified, batch_pages)
        if missing:
            # The cheap page classifier deliberately errs on the inclusive
            # side. A transition, advert or contents page can therefore be
            # selected even though two independent readers find no usable
            # offer. Skip only that page; the store-level minimum still blocks
            # incomplete or empty flyers before staging.
            log(
                f"[WARN] {store}: po dvojitom čítaní preskakujem strany "
                f"bez overenej akcie: {sorted(missing)}"
            )
        return verified
    except naklady.KreditVycerpany:
        raise
    except Exception as exc:
        _raise_if_transient(exc, f"{store}: overenie Sonnetom 5.5 dočasne zlyhalo")
        if haiku_offers:
            log(
                f"[WARN] {store}: Sonnet 5.5 dávku nepotvrdil "
                f"({type(exc).__name__}: {exc}); ponechávam iba už overené "
                "položky z Haiku"
            )
            return haiku_offers
        raise ValueError(
            f"{store}: extrakcia strán zlyhala aj po overení Sonnetom 5.5 "
            f"({type(exc).__name__}: {exc})"
        ) from exc


def _zdrojove_podklady():
    try:
        import zdrojove_podklady
    except ImportError:
        from app import zdrojove_podklady
    return zdrojove_podklady


def _source_page_hints(store, manifest, verified_texts=None):
    """Presné podklady od obchodu k stranám; chyba = žiadne podklady."""
    try:
        return _zdrojove_podklady().page_hints(
            store, manifest, log=log, verified_texts=verified_texts
        ) or {}
    except Exception as exc:
        if verified_texts is not None:
            verified_texts.clear()
        log(f"[WARN] {store}: podklady od obchodu preskakujem ({type(exc).__name__})")
        return {}


# Keď nesedí viac než štvrtina cien, chyba je skôr v texte PDF (iný formát,
# iné rozloženie) než v čítaní — vtedy sa nevyraďuje nič, len sa to zaloguje.
SOURCE_PRICE_MAX_MISMATCH = 0.25


def _verify_prices_against_source(store, offers, verified_texts):
    """Vyradí akcie, ktorých cena nie je v oficiálnom texte tej istej strany.

    Kontrola je bezplatná a nezávislá od modelu: text PDF pochádza priamo od
    obchodu a pre stranu sa použije len vtedy, keď sedí s jej kľúčovými slovami.
    Strany bez overeného textu ostávajú bez zmeny.
    """
    if not verified_texts:
        return offers
    source_prices = _zdrojove_podklady().source_prices
    prices_by_page = {}
    kept, rejected, checked = [], [], 0
    for offer in offers:
        page = offer.get("source_page")
        text = verified_texts.get(page)
        if not text:
            kept.append(offer)
            continue
        if page not in prices_by_page:
            prices_by_page[page] = source_prices(text)
        checked += 1
        price = float(offer["cena"])
        candidates = {f"{price:.2f}"}
        if offer.get("jednotka") == "kg":
            # Mäso a ryby Lidl tlačí „cena za 100 g“ (pstruh 1.39); model ich
            # zapíše za kilogram (13.90). Obe hodnoty sú tá istá cena.
            candidates.add(f"{price / 10:.2f}")
        if candidates & prices_by_page[page]:
            kept.append(offer)
        else:
            rejected.append(offer)
    if not checked:
        return offers
    if len(rejected) > checked * SOURCE_PRICE_MAX_MISMATCH:
        log(
            f"[WARN] {store}: kontrola cien voči PDF nesedí pri {len(rejected)}/{checked} "
            "akciách — pravdepodobne zmena formátu PDF, akcie ponechávam"
        )
        return offers
    log(
        f"[INFO] {store}: kontrola cien voči PDF: {checked - len(rejected)}/{checked} "
        f"overených, vyradené {len(rejected)}"
    )
    for offer in rejected:
        log(
            f"[INFO] {store}: vyradená s.{offer.get('source_page')} "
            f"{float(offer['cena']):.2f} EUR {ascii(offer.get('nazov'))} — cena nie je v PDF"
        )
    return kept


def _scan_hint(hint):
    first = str(hint or "").split("\n", 1)[0].strip()
    return f" ({first[:300]})" if first else ""


def _collect_validated_flyer(
        client, store, manifest, page_manifest, *, tesco_page_scans=None,
        tesco_page_paths=None, page_cache=None, page_hints=None):
    tesco_page_scans = tesco_page_scans or {}
    tesco_page_paths = tesco_page_paths or {}
    page_hints = page_hints or {}

    # 1) lacný sken náhľadov → ktoré strany sú potravinové
    thumbs = []
    for source_page, page in page_manifest.items():
        try:
            if source_page in tesco_page_scans:
                encoded = tesco_page_scans[source_page]
            elif page_cache is not None:
                encoded = image_bytes_b64(page_cache.get(source_page), SCAN_PX)
            else:
                encoded = get_b64(page["thumbnail_url"] or page["image_url"], SCAN_PX)
        except Exception as exc:
            _raise_if_transient(exc, f"{store}: náhľad strany {source_page} sa dočasne nepodarilo načítať")
            raise ValueError(f"{store}: náhľad strany {source_page} sa nepodarilo načítať") from exc
        if not encoded:
            raise ValueError(f"{store}: náhľad strany {source_page} sa nepodarilo načítať")
        thumbs.append((source_page, encoded))
    log(f"[INFO] {store}: {len(thumbs)} strán ({manifest['source_url']}), skenujem…")

    food = set()
    for batch in batches(thumbs, SCAN_BATCH_SIZE):
        content = []
        batch_pages = {source_page for source_page, _ in batch}
        for source_page, encoded in batch:
            content.append({
                "type": "text",
                "text": f"Strana {source_page}:{_scan_hint(page_hints.get(source_page))}",
            })
            content.append(img_block(encoded))
        content.append({"type": "text", "text": SCAN_PROMPT})
        food.update(_scan_food_pages(client, store, content, batch_pages))
    food = sorted(food)
    if not food:
        raise ValueError(f"{store}: v letáku neboli potvrdené potravinové strany")
    log(f"[INFO] {store}: potravinové strany {food} — čítam…")

    # 2) presné čítanie cien: Haiku 5.5, pri neistote iba daná dávka Sonnetom 5.5
    out = []
    for batch_pages in batches(food, READ_BATCH_SIZE):
        page_blocks = {}
        for source_page in batch_pages:
            content = page_blocks.setdefault(source_page, [])
            try:
                if source_page in tesco_page_paths:
                    encoded = image_bytes_b64(
                        tesco_page_paths[source_page].read_bytes(), READ_PX
                    )
                elif page_cache is not None:
                    encoded = image_bytes_b64(page_cache.get(source_page), READ_PX)
                else:
                    encoded = get_b64(page_manifest[source_page]["image_url"], READ_PX)
            except Exception as exc:
                _raise_if_transient(exc, f"{store}: strana {source_page} sa dočasne nepodarilo načítať")
                raise ValueError(f"{store}: strana {source_page} sa nepodarilo načítať") from exc
            if not encoded:
                raise ValueError(f"{store}: strana {source_page} sa nepodarilo načítať")
            content.append({"type": "text", "text": f"Zdrojová strana {source_page}:"})
            content.append(img_block(encoded))
            if page_hints.get(source_page):
                content.append({
                    "type": "text",
                    "text": f"Podklady od obchodu k strane {source_page}:\n{page_hints[source_page]}",
                })

        def content_for(pages, page_blocks=page_blocks):
            blocks = [block for page in pages for block in page_blocks[page]]
            if any(page_hints.get(page) for page in pages):
                blocks.append({"type": "text", "text": HINTS_PROMPT})
            blocks.append({"type": "text", "text": EXTRACT_PROMPT.format(store=store.upper())})
            return blocks

        out.extend(
            _read_offer_batch(
                client,
                store=store,
                manifest=manifest,
                batch_pages=batch_pages,
                content=content_for(batch_pages),
                content_for=content_for,
            )
        )
    if not out:
        raise ValueError(f"{store}: extrakcia nevrátila žiadne overené akcie")
    log(f"[INFO] {store}: {len(out)} akcií")
    return out


def _stage_official_tesco_pages(page_manifest, directory, page_bytes=None):
    """Download each protected page once and retain only small scans in RAM."""
    directory = Path(directory)
    scans = {}
    paths = {}
    page_bytes = page_bytes or {}
    for source_page, page in page_manifest.items():
        # The filename is derived solely from the already validated integer page
        # number. Neither the bridge URL nor its secret token reaches the path.
        path = directory / f"tesco-page-{source_page:03d}.jpeg"
        try:
            content = page_bytes.pop(source_page, None)
            if content is None:
                content = _download_official_tesco_page(page["image_url"])
            if not content:
                raise ValueError("prázdna odpoveď")
            path.write_bytes(content)
            scan_image = image_bytes_b64(content, SCAN_PX)
        except Exception:
            raise ValueError(
                f"tesco: strana {source_page} sa nepodarilo načítať"
            ) from None
        if not scan_image:
            raise ValueError(f"tesco: strana {source_page} sa nepodarilo načítať")
        scans[source_page] = scan_image
        paths[source_page] = path
    return scans, paths


def _safe_attempted_provenance(manifest, *, attempt_state=None):
    if not isinstance(manifest, dict):
        return None
    candidate = json.loads(json.dumps(manifest))
    if attempt_state is not None:
        candidate["attempt_state"] = attempt_state
    try:
        return provenance_from_manifest(candidate)
    except (KeyError, TypeError, ValueError):
        return None


def _page_retry_delays():
    raw = os.environ.get("UVARSI_PAGE_RETRY_DELAYS")
    if raw is None:
        return PAGE_RETRY_DELAYS
    try:
        return tuple(max(0.0, float(part)) for part in raw.split(",") if part.strip())
    except ValueError:
        return PAGE_RETRY_DELAYS


def _download_identity_page(store, url):
    """Stiahni stranu na overenie obsahu; dočasné zlyhanie skús znova."""
    delays = _page_retry_delays()
    for attempt in range(len(delays) + 1):
        try:
            if store == "tesco":
                return _download_official_tesco_page(url, strict=True)
            return get_image_bytes(url, strict=True)
        except TransientCollectionError:
            if attempt >= len(delays):
                raise
            time.sleep(delays[attempt])


def _denied_retry_delays():
    raw = os.environ.get("UVARSI_DENIED_RETRY_DELAYS")
    if raw is None:
        return DENIED_RETRY_DELAYS
    try:
        return tuple(max(0.0, float(part)) for part in raw.split(",") if part.strip())
    except ValueError:
        return DENIED_RETRY_DELAYS


def _attach_exact_content_identity(store, manifest, page_manifest):
    """Hash every official source page before AI, regardless of its opaque ID."""
    if manifest.get("collector_kind") != OFFICIAL_COLLECTOR_BY_STORE.get(store.capitalize()):
        return manifest, page_manifest, None

    enriched = json.loads(json.dumps(manifest))
    rows = {row["source_page"]: row for row in enriched["pages"]}
    page_bytes = PageByteSpool()
    content_hashes = []
    denied = []
    unavailable = []
    allowed = max(1, len(page_manifest) // DENIED_PAGES_PER_ALLOWED)
    for source_page, page in page_manifest.items():
        try:
            content = _download_identity_page(store, page["image_url"])
        except TransientCollectionError as exc:
            # 10. 10.: Tesco strana 28 striedala HTTP 502 a ne-obrázok aj po
            # opakovaní. Jedna takto nedostupná strana nesmie zastaviť obchod;
            # keď ich je viac, ide o výpadok zdroja a beh sa zopakuje neskôr.
            unavailable.append(source_page)
            content_hashes.append([source_page, "unavailable"])
            if len(denied) + len(unavailable) > allowed:
                page_bytes.cleanup()
                raise TransientCollectionError(
                    f"{store}: strana {source_page} — {exc}"
                ) from None
            continue
        except SourcePageDenied:
            denied.append(source_page)
            content_hashes.append([source_page, "access-denied"])
            continue
        except Exception:
            content = None
        if not content:
            attempted = _safe_attempted_provenance(
                enriched,
                attempt_state={
                    "content_hashes": content_hashes,
                    "failed_page": source_page,
                    "result": "unavailable",
                },
            )
            page_bytes.cleanup()
            raise ManifestPreparationError(
                f"{store}: obsah strany {source_page} sa nepodarilo overiť",
                attempted,
            )
        digest = hashlib.sha256(content).hexdigest()
        rows[source_page]["content_hash"] = digest
        content_hashes.append([source_page, digest])
        page_bytes.put(source_page, content)
    for delay in _denied_retry_delays():
        if len(denied) + len(unavailable) <= allowed:
            break
        log(f"[INFO] {store}: zdroj odmietol strany {denied[:10]} — o {delay:.0f} s skúsim znova")
        time.sleep(delay)
        for source_page in list(denied):
            try:
                content = _download_identity_page(
                    store, page_manifest[source_page]["image_url"]
                )
            except (SourcePageDenied, TransientCollectionError):
                continue
            except Exception:
                content = None
            if not content:
                continue
            digest = hashlib.sha256(content).hexdigest()
            rows[source_page]["content_hash"] = digest
            content_hashes[content_hashes.index([source_page, "access-denied"])] = [
                source_page, digest,
            ]
            page_bytes.put(source_page, content)
            denied.remove(source_page)
    skipped = sorted(denied + unavailable)
    if skipped:
        if len(skipped) > allowed:
            page_bytes.cleanup()
            raise TransientCollectionError(
                f"{store}: zdroj odmietol {len(skipped)} strán {skipped[:10]} "
                f"(povolených najviac {allowed}) — skúsim neskôr"
            )
        # Jedna strana, ktorú zdroj trvalo odmieta alebo nevydá, nesmie
        # zastaviť celý obchod. Vynecháme ju viditeľne: v manifeste aj v logu.
        log(f"[WARN] {store}: zdroj nevydal strany {skipped} — čítam leták bez nich")
        if denied:
            enriched["denied_pages"] = denied
        if unavailable:
            enriched["unavailable_pages"] = unavailable
        for source_page in skipped:
            rows.pop(source_page, None)
    exact = hashlib.sha256(json.dumps(
        content_hashes, separators=(",", ":")
    ).encode("ascii")).hexdigest()
    enriched["content_identity"] = f"page-content-sha256:{exact}"
    if not enriched.get("source_identity"):
        enriched["source_identity"] = enriched["content_identity"]
    return enriched, rows, page_bytes


def prepare_store_collection(store, today=None):
    """Resolve and validate the free source manifest before any paid AI call."""
    if today is None:
        pages, manifest = store_pages(store)
    else:
        # Predčítanie: leták, ktorý platí až od `today` v budúcnosti.
        pages, manifest = store_pages(store, today=today)
    if not pages:
        raise ManifestPreparationError(
            f"{store}: leták s konečnou platnosťou nebol nájdený",
            _safe_attempted_provenance(manifest),
        )
    try:
        page_manifest = validate_flyer_manifest(pages, manifest, store=store)
    except ValueError as exc:
        raise ManifestPreparationError(
            str(exc), _safe_attempted_provenance(manifest)
        ) from exc
    manifest, page_manifest, page_bytes = _attach_exact_content_identity(
        store, manifest, page_manifest
    )
    return PreparedCollection(
        pages=pages,
        manifest=manifest,
        page_manifest=page_manifest,
        provenance=provenance_from_manifest(manifest),
        page_bytes=page_bytes,
    )


def zbieraj(client, store, prepared=None):
    prepared = prepared or prepare_store_collection(store)
    pages = prepared.pages
    manifest = prepared.manifest
    page_manifest = prepared.page_manifest
    verified_texts = {}
    hints = _source_page_hints(store, manifest, verified_texts=verified_texts)

    try:
        if store == "tesco" and manifest.get("collector_kind") == "official-tesco-viewer":
            # TemporaryDirectory removes protected originals after success and after
            # every exception. Read-size images are created only for the active batch.
            with tempfile.TemporaryDirectory(prefix="uvarsi-tesco-") as directory:
                scans, paths = _stage_official_tesco_pages(
                    page_manifest, directory, prepared.page_bytes
                )
                return _collect_validated_flyer(
                    client,
                    store,
                    manifest,
                    page_manifest,
                    tesco_page_scans=scans,
                    tesco_page_paths=paths,
                    page_hints=hints,
                )

        offers = _collect_validated_flyer(
            client,
            store,
            manifest,
            page_manifest,
            page_cache=prepared.page_bytes,
            page_hints=hints,
        )
        return _verify_prices_against_source(store, offers, verified_texts)
    finally:
        cleanup = getattr(prepared.page_bytes, "cleanup", None)
        if cleanup is not None:
            cleanup()


def _unique_offer_count(week, offers):
    keys = set()
    for offer in offers:
        validate_offer(offer)
        keys.add(offer_key_for(week, offer))
    return len(keys)


def _collection_provenance(offers, provenance=None):
    if not offers:
        return CollectionProvenance(None, None, None, None)
    urls = {item.get("source_url") for item in offers if isinstance(item, dict)}
    starts = {item.get("valid_from") for item in offers if isinstance(item, dict)}
    ends = {item.get("valid_to") for item in offers if isinstance(item, dict)}
    if len(urls) != 1 or not starts or not ends:
        raise ValueError("zber nemá jednotnú internú provenienciu")
    source_url = urls.pop()
    collector_kind = source_policy.collector_kind_for_url(source_url)
    if collector_kind is None:
        raise ValueError("zber používa neznámy zdroj")
    if provenance is not None:
        stores = {
            str(item.get("obchod", "")).strip().capitalize()
            for item in offers if isinstance(item, dict)
        }
        if (
            len(stores) != 1
            or not _source_url_matches_collector(
                next(iter(stores)), provenance.collector_kind, source_url
            )
            or provenance.valid_from != min(starts)
            or provenance.valid_to != max(ends)
            or not re.fullmatch(r"[0-9a-f]{64}", provenance.source_fingerprint or "")
        ):
            raise ValueError("manifest a zozbierané akcie nemajú rovnakú provenienciu")
        return provenance
    facts = []
    for item in offers:
        facts.append({
            key: item.get(key)
            for key in (
                "obchod", "nazov", "kategoria", "cena", "povodna", "zlava",
                "jednotka", "source_url", "source_page", "valid_from", "valid_to",
                "cena_s_kartou", "zlava_s_kartou", "vernostny_program",
                "minimalny_nakup", "podmienka_s_kartou",
            )
        })
    fingerprint = hashlib.sha256(json.dumps(
        sorted(facts, key=lambda item: json.dumps(item, sort_keys=True, default=str)),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()
    return CollectionProvenance(
        collector_kind, fingerprint, min(starts), max(ends)
    )


def record_store_outcome(
    con, week, store, status, count=0, detail=None, offers=None, *, staging=False,
    provenance=None,
):
    """Zapíš výsledok zberu jedného obchodu, aby bol čiastočný beh viditeľný."""
    provenance = (
        _collection_provenance(offers, provenance)
        if status == "ok"
        else CollectionProvenance(None, None, None, None)
    )
    table = "zber_staging_stav" if staging else "zber_stav"
    con.execute(
        f"""INSERT INTO {table}
           (tyzden, obchod, stav, pocet, detail, data_version,
            collector_kind,source_fingerprint,valid_from,valid_to,updated)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
           ON CONFLICT(tyzden, obchod) DO UPDATE SET
             stav=excluded.stav, pocet=excluded.pocet,
             detail=excluded.detail, data_version=excluded.data_version,
             collector_kind=excluded.collector_kind,
             source_fingerprint=excluded.source_fingerprint,
             valid_from=excluded.valid_from,valid_to=excluded.valid_to,
             updated=excluded.updated""",
        (
            week, store, status, count, detail, COLLECTION_DATA_VERSION,
            provenance.collector_kind, provenance.source_fingerprint,
            provenance.valid_from, provenance.valid_to,
        ),
    )


def _claim_row(con, week, store):
    return con.execute(
        "SELECT owner,source_fingerprint,expires_at FROM zber_claim "
        "WHERE tyzden=? AND obchod=?",
        (week, store),
    ).fetchone()


def claim_store_collection(
    con, week, store, owner, source_fingerprint, *, now=None,
    lease_seconds=COLLECTION_LEASE_SECONDS,
):
    """Atomically claim one paid store read; reclaim only a bounded stale lease."""
    if con.in_transaction:
        raise RuntimeError("collection claim requires a clean connection")
    if (
        not isinstance(owner, str) or not owner
        or not re.fullmatch(r"[0-9a-f]{64}", source_fingerprint or "")
        or not 60 <= lease_seconds <= COLLECTION_LEASE_SECONDS
    ):
        raise ValueError("invalid collection claim")
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)
    now = now.astimezone(datetime.timezone.utc)
    expires = now + datetime.timedelta(seconds=lease_seconds)
    now_text = now.isoformat(timespec="seconds")
    expires_text = expires.isoformat(timespec="seconds")
    con.execute("BEGIN IMMEDIATE")
    try:
        current = _claim_row(con, week, store)
        if current is not None:
            try:
                current_expiry = datetime.datetime.fromisoformat(current[2])
            except (TypeError, ValueError):
                current_expiry = now
            if current_expiry.tzinfo is None:
                current_expiry = current_expiry.replace(tzinfo=datetime.timezone.utc)
            if current[0] != owner and current_expiry > now:
                con.rollback()
                return False
        con.execute(
            """INSERT INTO zber_claim
               (tyzden,obchod,owner,source_fingerprint,claimed_at,expires_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(tyzden,obchod) DO UPDATE SET
                 owner=excluded.owner,
                 source_fingerprint=excluded.source_fingerprint,
                 claimed_at=excluded.claimed_at,
                 expires_at=excluded.expires_at""",
            (week, store, owner, source_fingerprint, now_text, expires_text),
        )
    except Exception:
        con.rollback()
        raise
    else:
        con.commit()
        return True


def renew_store_claim(
    con, week, store, owner, source_fingerprint, *, now=None,
    lease_seconds=COLLECTION_LEASE_SECONDS,
):
    """Extend only the exact lease still owned by this collector."""
    if con.in_transaction:
        raise RuntimeError("collection renewal requires a clean connection")
    if (
        not isinstance(owner, str) or not owner
        or not re.fullmatch(r"[0-9a-f]{64}", source_fingerprint or "")
        or not 60 <= lease_seconds <= COLLECTION_LEASE_SECONDS
    ):
        raise ValueError("invalid collection renewal")
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)
    now = now.astimezone(datetime.timezone.utc)
    expires = now + datetime.timedelta(seconds=lease_seconds)
    con.execute("BEGIN IMMEDIATE")
    try:
        current = _claim_row(con, week, store)
        if (
            current is None
            or current[0] != owner
            or current[1] != source_fingerprint
        ):
            con.rollback()
            return False
        con.execute(
            "UPDATE zber_claim SET expires_at=? "
            "WHERE tyzden=? AND obchod=? AND owner=? AND source_fingerprint=?",
            (
                expires.isoformat(timespec="seconds"),
                week,
                store,
                owner,
                source_fingerprint,
            ),
        )
    except Exception:
        con.rollback()
        raise
    else:
        con.commit()
        return True


def release_store_claim(con, week, store, owner):
    if con.in_transaction:
        raise RuntimeError("claim release requires a clean connection")
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute(
            "DELETE FROM zber_claim WHERE tyzden=? AND obchod=? AND owner=?",
            (week, store, owner),
        )
    except Exception:
        con.rollback()
        raise
    else:
        con.commit()


def _require_claim_owner(con, week, store, owner):
    if owner is None:
        return
    current = _claim_row(con, week, store)
    if current is None or current[0] != owner:
        raise RuntimeError("collection lease is no longer owned")


def stage_store_collection(con, week, store, offers, *, owner=None, provenance=None):
    """Commit one complete store into the inactive layer, never into active offers."""
    offers = list(offers)
    unique_count = _unique_offer_count(week, offers)
    if unique_count < MIN_VERIFIED_OFFERS_PER_STORE:
        raise ValueError(
            f"{store.lower()}: iba {unique_count} unikátnych overených akcií; "
            f"minimum je {MIN_VERIFIED_OFFERS_PER_STORE}"
        )
    if con.in_transaction:
        raise RuntimeError("store staging requires a clean connection")
    con.execute("BEGIN IMMEDIATE")
    try:
        _require_claim_owner(con, week, store, owner)
        stage_store_week(con, week, store, offers)
        record_store_outcome(
            con, week, store, "ok", unique_count, offers=offers, staging=True,
            provenance=provenance,
        )
        con.execute(
            """UPDATE zber_staging_stav SET
                 attempted_collector_kind=NULL,attempted_fingerprint=NULL,
                 attempted_valid_from=NULL,attempted_valid_to=NULL,
                 failure_kind=NULL,failure_identity=NULL
               WHERE tyzden=? AND obchod=?""",
            (week, store),
        )
    except Exception:
        con.rollback()
        raise
    else:
        con.commit()


def record_stage_failure(
    con, week, store, detail, *, owner=None, attempted_provenance=None,
    structural=False, failure_identity=None,
):
    """Persist a failed attempt without changing active offers or active status."""
    if con.in_transaction:
        raise RuntimeError("failure staging requires a clean connection")
    con.execute("BEGIN IMMEDIATE")
    try:
        try:
            _require_claim_owner(con, week, store, owner)
        except RuntimeError:
            con.rollback()
            return False
        current = con.execute(
            "SELECT stav FROM zber_staging_stav WHERE tyzden=? AND obchod=?",
            (week, store),
        ).fetchone()
        if current is None:
            record_store_outcome(
                con, week, store, "fail", 0, detail, staging=True
            )
        else:
            con.execute(
                "UPDATE zber_staging_stav SET detail=?,updated=CURRENT_TIMESTAMP "
                "WHERE tyzden=? AND obchod=?",
                (detail, week, store),
            )
        attempted = attempted_provenance or CollectionProvenance(None, None, None, None)
        if structural and attempted_provenance is not None and failure_identity is None:
            failure_identity = structural_failure_identity(store, attempted_provenance)
        con.execute(
            """UPDATE zber_staging_stav SET
                 attempted_collector_kind=?,attempted_fingerprint=?,
                 attempted_valid_from=?,attempted_valid_to=?,failure_kind=?,
                 failure_identity=?
               WHERE tyzden=? AND obchod=?""",
            (
                attempted.collector_kind, attempted.source_fingerprint,
                attempted.valid_from, attempted.valid_to,
                "structural" if structural else "transient", failure_identity,
                week, store,
            ),
        )
    except Exception:
        con.rollback()
        raise
    else:
        con.commit()
        return True


def clear_stale_stage_failure(con, week, store):
    """Zmaž príznak zlyhania z platného stagingu, ktorý sa práve znova použil.

    Neskorší neúspešný pokus (napr. jedna strana sa dočasne nestiahla) zapíše
    failure_kind aj na riadok, ktorého staging je stále zdravý. Zberač taký
    obchod správne použije znova, ale dozorca ho podľa failure_kind počíta ako
    chýbajúci — zverejnenie by sa zaseklo na celý týždeň (Tesco 28. 9. a 5. 10.).
    """
    if con.in_transaction:
        con.commit()
    with con:
        cursor = con.execute(
            """UPDATE zber_staging_stav SET
                 failure_kind=NULL,failure_identity=NULL,
                 attempted_collector_kind=NULL,attempted_fingerprint=NULL,
                 attempted_valid_from=NULL,attempted_valid_to=NULL
               WHERE tyzden=? AND obchod=? AND stav='ok'
                 AND failure_kind IS NOT NULL""",
            (week, store),
        )
    if cursor.rowcount:
        log(f"[INFO] {store.lower()}: staging je platný — mažem starý príznak zlyhania")
    return bool(cursor.rowcount)


def unchanged_structural_failure(
    con, week, store, source_fingerprint, *, failure_identity=None,
):
    row = con.execute(
        "SELECT failure_kind,attempted_fingerprint,failure_identity "
        "FROM zber_staging_stav "
        "WHERE tyzden=? AND obchod=?",
        (week, store),
    ).fetchone()
    if not row or row[0] != "structural":
        return False
    same_identity = failure_identity is None or row[2] == failure_identity
    if row[1] == source_fingerprint and same_identity:
        return True
    if con.in_transaction:
        raise RuntimeError("failure reset requires a clean connection")
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute(
            """UPDATE zber_staging_stav SET
                 attempted_collector_kind=NULL,attempted_fingerprint=NULL,
                 attempted_valid_from=NULL,attempted_valid_to=NULL,
                 failure_kind=NULL,failure_identity=NULL
               WHERE tyzden=? AND obchod=? AND failure_kind='structural'
                 AND (attempted_fingerprint<>? OR COALESCE(failure_identity,'')<>?)""",
            (week, store, source_fingerprint, failure_identity or ""),
        )
    except Exception:
        con.rollback()
        raise
    else:
        con.commit()
    return False


def staged_store_problem(
    con, week, store, *, today, require_approved=False,
    expected_fingerprint=None,
):
    """Name the first reason one staged store cannot be safely reused."""
    status = con.execute(
        """SELECT stav,pocet,data_version,collector_kind,source_fingerprint,
                  valid_from,valid_to
           FROM zber_staging_stav WHERE tyzden=? AND obchod=?""",
        (week, store),
    ).fetchone()
    if status is None:
        return "missing"
    if status[0] != "ok":
        return "failed"
    if int(status[2] or 0) != COLLECTION_DATA_VERSION:
        return "data_version"
    collector_kind = status[3]
    if not _operational_source(store, collector_kind):
        return "source_not_official"
    if require_approved and not source_policy.approved_source(store, collector_kind):
        return "source_not_approved"
    fingerprint = status[4]
    if re.fullmatch(r"[0-9a-f]{64}", fingerprint or "") is None:
        return "invalid_provenance"
    if expected_fingerprint is not None and fingerprint != expected_fingerprint:
        return "source_changed"
    try:
        status_from = datetime.date.fromisoformat(status[5])
        status_to = datetime.date.fromisoformat(status[6])
    except (TypeError, ValueError):
        return "invalid_validity"
    if not status_from <= today <= status_to:
        return "not_current"

    cursor = con.execute(
        "SELECT * FROM akcie_staging WHERE tyzden=? AND obchod=?",
        (week, store),
    )
    columns = [column[0] for column in cursor.description]
    staged = [dict(zip(columns, row)) for row in cursor.fetchall()]
    unique_keys = {
        canonical_offer_key(row.get("offer_key")) for row in staged
    }
    if (
        len(unique_keys) < MIN_VERIFIED_OFFERS_PER_STORE
        or int(status[1] or 0) != len(unique_keys)
    ):
        return "too_few_offers"
    source_urls = {row["source_url"] for row in staged}
    if len(source_urls) != 1:
        return "mixed_provenance"
    source_url = next(iter(source_urls))
    try:
        expected_kind = source_policy.collector_kind_for_url(source_url)
    except ValueError:
        return "invalid_provenance"
    if not _source_url_matches_collector(store, collector_kind, source_url):
        return "invalid_provenance"

    # Leták môže mať akcie s kratšou platnosťou (napr. len do pondelka).
    # Ich skončenie počas týždňa nesmie zneplatniť celý obchod — inak by sa
    # v stredu nedal zverejniť nový leták iného obchodu (incident 14. 10.).
    # Neplatné dnes sú len neaktívne riadky; zobrazovanie ich filtruje podľa
    # dátumu. Obchod musí mať stále dosť dnes platných akcií.
    current = set()
    for offer in staged:
        try:
            offer_from = datetime.date.fromisoformat(offer["valid_from"])
            offer_to = datetime.date.fromisoformat(offer["valid_to"])
        except (TypeError, ValueError):
            return "invalid_offer_rows"
        if (
            offer_from > offer_to
            or offer_from < status_from
            or offer_to > status_to
            or not offer_key_matches(offer.get("offer_key"), week, offer)
        ):
            return "invalid_offer_rows"
        if offer_from <= today <= offer_to:
            current.add(canonical_offer_key(offer.get("offer_key")))
    if len(current) < MIN_VERIFIED_OFFERS_PER_STORE:
        return "not_current"
    return None


def staged_upcoming_store_ready(
    con, week, store, *, today, within_days=None,
):
    """True, keď staging drží najbližší leták, ktorý začne do within_days dní.

    Dnešné ponuky ešte nie sú, ale pripravený budúci leták sa nesmie zahodiť
    ani prepísať plateným fallbackom. Platnosť ostáva pôvodná.
    """
    if within_days is None:
        within_days = KAUFLAND_UPCOMING_PRESTAGE_DAYS
    if within_days <= 0:
        return False
    status = con.execute(
        """SELECT stav,pocet,data_version,collector_kind,source_fingerprint,
                  valid_from,valid_to,failure_kind
           FROM zber_staging_stav WHERE tyzden=? AND obchod=?""",
        (week, store),
    ).fetchone()
    if status is None or status[0] != "ok":
        return False
    if int(status[2] or 0) != COLLECTION_DATA_VERSION:
        return False
    if not _operational_source(store, status[3]):
        return False
    if re.fullmatch(r"[0-9a-f]{64}", status[4] or "") is None:
        return False
    try:
        status_from = datetime.date.fromisoformat(status[5])
        status_to = datetime.date.fromisoformat(status[6])
    except (TypeError, ValueError):
        return False
    horizon = today + datetime.timedelta(days=within_days)
    if not today < status_from <= horizon or status_to < status_from:
        return False

    cursor = con.execute(
        "SELECT * FROM akcie_staging WHERE tyzden=? AND obchod=?",
        (week, store),
    )
    columns = [column[0] for column in cursor.description]
    staged = [dict(zip(columns, row)) for row in cursor.fetchall()]
    unique_keys = {
        canonical_offer_key(row.get("offer_key")) for row in staged
    }
    if (
        len(unique_keys) < MIN_VERIFIED_OFFERS_PER_STORE
        or int(status[1] or 0) != len(unique_keys)
    ):
        return False
    source_urls = {row["source_url"] for row in staged}
    if len(source_urls) != 1:
        return False
    if not _source_url_matches_collector(store, status[3], next(iter(source_urls))):
        return False
    upcoming = set()
    for offer in staged:
        try:
            offer_from = datetime.date.fromisoformat(offer["valid_from"])
            offer_to = datetime.date.fromisoformat(offer["valid_to"])
        except (TypeError, ValueError):
            return False
        if (
            offer_from > offer_to
            or offer_from < status_from
            or offer_to > status_to
            or not offer_key_matches(offer.get("offer_key"), week, offer)
        ):
            return False
        if today < offer_from <= horizon:
            upcoming.add(canonical_offer_key(offer.get("offer_key")))
    return len(upcoming) >= MIN_VERIFIED_OFFERS_PER_STORE


def bootstrap_active_store_stage(
    con, week, store, *, today, expected_provenance=None,
):
    """Reuse a current verified active store without another paid read.

    Tesco's leaflet runs Wednesday to Tuesday, so on Monday the still-valid
    leaflet sits in last week's active layer. With the exact same official
    provenance it is carried into the new week instead of being read again.
    """
    active_week = week
    status = con.execute(
        """SELECT stav,pocet,data_version,collector_kind,source_fingerprint,
                  valid_from,valid_to
           FROM zber_stav WHERE tyzden=? AND obchod=?""",
        (week, store),
    ).fetchone()
    if status is None and expected_provenance is not None:
        try:
            active_week = (
                datetime.date.fromisoformat(week) - datetime.timedelta(days=7)
            ).isoformat()
        except (TypeError, ValueError):
            return False
        status = con.execute(
            """SELECT stav,pocet,data_version,collector_kind,source_fingerprint,
                      valid_from,valid_to
               FROM zber_stav WHERE tyzden=? AND obchod=?""",
            (active_week, store),
        ).fetchone()
    if (
        status is None or status[0] != "ok"
        or int(status[2] or 0) != COLLECTION_DATA_VERSION
        or not _operational_source(store, status[3])
        or re.fullmatch(r"[0-9a-f]{64}", status[4] or "") is None
    ):
        return False
    active_provenance = CollectionProvenance(status[3], status[4], status[5], status[6])
    if expected_provenance is not None and active_provenance != expected_provenance:
        return False
    if expected_provenance is None and store != "Kaufland":
        # Lidl/Tesco need the current official manifest to prove exact identity.
        return False
    try:
        valid_from = datetime.date.fromisoformat(status[5])
        valid_to = datetime.date.fromisoformat(status[6])
    except (TypeError, ValueError):
        return False
    if not valid_from <= today <= valid_to:
        return False

    cursor = con.execute(
        "SELECT * FROM akcie WHERE tyzden=? AND obchod=?", (active_week, store)
    )
    columns = [column[0] for column in cursor.description]
    offers = [dict(zip(columns, row)) for row in cursor.fetchall()]
    try:
        unique_count = _unique_offer_count(active_week, offers)
    except (TypeError, ValueError):
        return False
    if (
        unique_count < MIN_VERIFIED_OFFERS_PER_STORE
        or int(status[1] or 0) != unique_count
        or any(
            not offer_key_matches(row.get("offer_key"), active_week, row)
            for row in offers
        )
    ):
        return False
    if active_week != week:
        # Kľúče a týždeň sa prepočítajú pre nový týždeň pri stagingu.
        offers = [
            {key: value for key, value in row.items()
             if key not in ("tyzden", "offer_key", "id")}
            for row in offers
        ]
    source_urls = {row.get("source_url") for row in offers}
    if len(source_urls) != 1:
        return False
    source_url = next(iter(source_urls))
    if not _source_url_matches_collector(store, status[3], source_url):
        return False
    if expected_provenance is None:
        # Kaufland's official collector fingerprints the exact normalized facts.
        # Recompute those facts instead of relabelling old rows as new provenance.
        try:
            if _collection_provenance(offers).source_fingerprint != status[4]:
                return False
        except (TypeError, ValueError):
            return False

    if con.in_transaction:
        raise RuntimeError("bootstrap requires a clean connection")
    con.execute("BEGIN IMMEDIATE")
    try:
        stage_store_week(con, week, store, offers)
        record_store_outcome(
            con, week, store, "ok", unique_count, offers=offers,
            staging=True, provenance=active_provenance,
        )
    except Exception:
        con.rollback()
        raise
    else:
        con.commit()
        return True


def carry_over_unavailable_leaflet(con, week, store, *, today):
    """Keď zdroj odmieta strany, ponechaj minulotýždňový leták s rovnakou platnosťou.

    Presný odtlačok obsahu sa bez všetkých strán spočítať nedá. Oficiálny
    manifest (zadarmo, bez strán) však stále hlási ten istý zberač a presne
    tie isté dátumy platnosti ako overený leták z minulého týždňa.
    """
    try:
        _pages, manifest = store_pages(store.lower())
        kind = manifest["collector_kind"]
        valid = (manifest["valid_from"], manifest["valid_to"])
        previous = (
            datetime.date.fromisoformat(week) - datetime.timedelta(days=7)
        ).isoformat()
    except Exception:
        return False
    row = con.execute(
        """SELECT collector_kind,source_fingerprint,valid_from,valid_to
           FROM zber_stav WHERE tyzden=? AND obchod=? AND stav='ok'""",
        (previous, store),
    ).fetchone()
    if row is None or row[0] != kind or (row[2], row[3]) != valid:
        return False
    return bootstrap_active_store_stage(
        con, week, store, today=today,
        expected_provenance=CollectionProvenance(*row),
    )


def staged_week_readiness(con, week, *, today=None, require_approved=False):
    """Return whether one current, complete three-store stage exists."""
    today = today or business_day()
    if not isinstance(today, datetime.date) or isinstance(today, datetime.datetime):
        return False, {"week": "invalid_today"}
    expected_week = (today - datetime.timedelta(days=today.weekday())).isoformat()
    if week != expected_week:
        return False, {"week": "not_current"}

    reasons = {}
    for store in ("Kaufland", "Tesco", "Lidl"):
        problem = staged_store_problem(
            con,
            week,
            store,
            today=today,
            require_approved=require_approved,
        )
        if problem:
            reasons[store] = problem
    return not reasons, reasons


def promote_staged_week(con, week, *, today=None):
    """Publish all three staged stores in one BEGIN IMMEDIATE transaction."""
    today = today or business_day()
    ready, _ = staged_week_readiness(con, week, today=today)
    if not ready:
        return False
    if con.in_transaction:
        raise RuntimeError("promotion requires a clean connection")

    con.execute("BEGIN IMMEDIATE")
    try:
        ready, _ = staged_week_readiness(con, week, today=today)
        if not ready:
            con.rollback()
            return False
        stores = ("Kaufland", "Tesco", "Lidl")
        replace_active_week_from_staging(con, week, stores)
        for store in stores:
            cursor = con.execute(
                "SELECT * FROM akcie_staging WHERE tyzden=? AND obchod=?",
                (week, store),
            )
            columns = [column[0] for column in cursor.description]
            offers = [dict(zip(columns, row)) for row in cursor.fetchall()]
            status = con.execute(
                """SELECT collector_kind,source_fingerprint,valid_from,valid_to
                   FROM zber_staging_stav WHERE tyzden=? AND obchod=?""",
                (week, store),
            ).fetchone()
            provenance = CollectionProvenance(*status)
            record_store_outcome(
                con,
                week,
                store,
                "ok",
                _unique_offer_count(week, offers),
                offers=offers,
                provenance=provenance,
            )
    except Exception:
        con.rollback()
        raise
    else:
        con.commit()
        return True


def official_kaufland_main():
    """Bezplatná opravná cesta pre Kaufland; nikdy nenačíta Anthropic kľúč."""
    tyz = monday()
    con = db()
    try:
        offers = official_kaufland_offers()
        if len(offers) < MIN_VERIFIED_OFFERS_PER_STORE:
            raise ValueError(
                f"kaufland: iba {len(offers)} overených oficiálnych akcií; "
                f"minimum je {MIN_VERIFIED_OFFERS_PER_STORE}"
            )
        stage_store_collection(con, tyz, "Kaufland", offers)
    except Exception as exc:
        con.rollback()
        raise SystemExit(f"Oficiálny zber Kauflandu zlyhal: {exc}") from None
    finally:
        con.close()
    log(
        f"[OK] Kaufland: {len(offers)} oficiálnych akcií bezpečne "
        "pripravených v stagingu bez AI; čakajú na overený bloček."
    )


def collection_budget_purpose(con, week, selected_stores):
    """Use a separate bounded budget for a schema reread and one safe repair."""
    stores = [store.capitalize() for store in selected_stores]
    if not stores:
        return "zber_letakov"
    placeholders = ",".join("?" for _ in stores)
    rows = con.execute(
        f"SELECT stav, data_version FROM zber_staging_stav WHERE tyzden=? AND obchod IN ({placeholders})",
        (week, *stores),
    ).fetchall()
    if rows and any(
        row["stav"] != "ok" or int(row["data_version"] or 0) < COLLECTION_DATA_VERSION
        for row in rows
    ):
        return "zber_migracia"
    return "zber_letakov"


def guard_known_credit_before_source_download(con):
    """Avoid re-downloading a whole flyer during the known credit cooldown.

    The source download itself is free, but it can be dozens of pages.  Once
    Anthropic has already reported an empty balance, the guarded client would
    reject the later model request anyway.  This is only a read-only hint; the
    guarded model call still reserves the single recovery probe atomically.
    """
    if not naklady.kredit_stav(con)["vycerpany"]:
        return
    try:
        probe_ready = naklady.kreditovy_probe_je_pripraveny(
            con, ucel="zber_letakov"
        )
    except naklady.RozpocetVycerpany as refusal:
        raise SystemExit(f"Zber odkladám — {refusal}") from None
    if not probe_ready:
        refusal = naklady.KreditVycerpany(ucel="zber_letakov")
        raise SystemExit(
            f"Zber zastavený — KREDIT_VYCERPANY: {refusal}"
        ) from None


def main(stores=None):
    selected_stores = list(dict.fromkeys(stores or STORES))
    unknown = [store for store in selected_stores if store not in STORES]
    if unknown:
        raise ValueError(f"Neznámy obchod: {', '.join(unknown)}")
    tyz = monday()
    con = db()
    today = business_day()
    # Týždeň a deň sa čítajú v dvoch volaniach (medzi nimi bežia migrácie DB).
    # Tesne po polnoci z nedele na pondelok by tak mohli patriť do rôznych
    # týždňov a beh by platene zbieral do starého týždňa. Týždeň preto vždy
    # odvodíme od toho istého dňa, s ktorým beh ďalej pracuje.
    week_of_today = (today - datetime.timedelta(days=today.weekday())).isoformat()
    if week_of_today != tyz:
        log(f"[WARN] týždeň {tyz} nesedí s dňom {today} — používam {week_of_today}")
        tyz = week_of_today
    reusable_stores, failures, structural_failures = [], [], []
    free_collected, free_total = [], 0
    suppressed, busy = [], []
    prepared_by_store = {}
    expected_week = (today - datetime.timedelta(days=today.weekday())).isoformat()
    stores_to_collect = []
    for store in selected_stores:
        display_store = store.capitalize()
        if store == "kaufland" and tyz == expected_week:
            problem = staged_store_problem(
                con, tyz, display_store, today=today
            )
            if problem is None:
                clear_stale_stage_failure(con, tyz, display_store)
                reusable_stores.append(store)
                continue
            if bootstrap_active_store_stage(
                con, tyz, display_store, today=today
            ) and staged_store_problem(
                con, tyz, display_store, today=today
            ) is None:
                reusable_stores.append(store)
                continue
            if _operational_source(
                display_store, OFFICIAL_COLLECTOR_BY_STORE[display_store]
            ):
                try:
                    official_offers = official_kaufland_offers(today=today)
                    official_provenance = _collection_provenance(official_offers)
                    stage_store_collection(
                        con,
                        tyz,
                        display_store,
                        official_offers,
                        provenance=official_provenance,
                    )
                except Exception as exc:
                    log(f"[WARN] kaufland: oficiálny zber zlyhal ({exc})")
                    if staged_upcoming_store_ready(
                        con, tyz, display_store, today=today
                    ):
                        clear_stale_stage_failure(con, tyz, display_store)
                        log(
                            "[INFO] kaufland: oficiálny zdroj zlyhal, "
                            "ponechávam už pripravený budúci leták"
                        )
                        reusable_stores.append(store)
                        continue
                else:
                    free_collected.append(store)
                    free_total += len(official_offers)
                    continue
        guard_known_credit_before_source_download(con)
        try:
            prepared = prepare_store_collection(store)
        except TransientCollectionError as exc:
            # Zdroj je dočasne nedostupný: nič sa nezaplatilo a leták nie je
            # chybný. Ak ešte platí ten istý leták ako minulý týždeň, ostane.
            if tyz == expected_week and carry_over_unavailable_leaflet(
                con, tyz, display_store, today=today
            ):
                log(f"[OK] {display_store}: zdroj je dočasne nedostupný, "
                    "platný leták z minulého týždňa ostáva")
                reusable_stores.append(store)
                continue
            failures.append(store)
            record_stage_failure(
                con,
                tyz,
                display_store,
                str(exc)[:300],
                structural=False,
            )
            log(f"[ERROR] {store}: zdroj letáku je dočasne nedostupný ({exc})")
            continue
        except ValueError as exc:
            attempted = getattr(exc, "attempted_provenance", None)
            failure_identity = (
                structural_failure_identity(display_store, attempted)
                if attempted is not None else None
            )
            if attempted is not None and unchanged_structural_failure(
                con,
                tyz,
                display_store,
                attempted.source_fingerprint,
                failure_identity=failure_identity,
            ):
                suppressed.append(store)
                continue
            failures.append(store)
            structural_failures.append(store)
            record_stage_failure(
                con,
                tyz,
                display_store,
                str(exc)[:300],
                attempted_provenance=attempted,
                structural=True,
                failure_identity=failure_identity,
            )
            log(f"[ERROR] {store}: vstupný manifest zlyhal ({exc})")
            continue
        prepared_by_store[store] = prepared
        zapis_do_kalendara(con, display_store, prepared.manifest, today)
        provenance = prepared.provenance
        failure_identity = structural_failure_identity(display_store, provenance)

        if not _operational_source(display_store, provenance.collector_kind):
            if unchanged_structural_failure(
                con,
                tyz,
                display_store,
                provenance.source_fingerprint,
                failure_identity=failure_identity,
            ):
                suppressed.append(store)
                continue
            record_stage_failure(
                con,
                tyz,
                display_store,
                "aktuálny manifest nemá schválený oficiálny zdroj",
                attempted_provenance=provenance,
                structural=True,
                failure_identity=failure_identity,
            )
            failures.append(store)
            structural_failures.append(store)
            continue

        if tyz == expected_week:
            problem = staged_store_problem(
                con,
                tyz,
                display_store,
                today=today,
                expected_fingerprint=provenance.source_fingerprint,
            )
            if problem:
                bootstrap_active_store_stage(
                    con,
                    tyz,
                    display_store,
                    today=today,
                    expected_provenance=provenance,
                )
            problem = staged_store_problem(
                con,
                tyz,
                display_store,
                today=today,
                expected_fingerprint=provenance.source_fingerprint,
            )
            if problem is None:
                clear_stale_stage_failure(con, tyz, display_store)
                reusable_stores.append(store)
                continue
            if stage_prefetched_leaflet(con, tyz, display_store, provenance):
                free_collected.append(store)
                free_total += con.execute(
                    "SELECT pocet FROM zber_staging_stav WHERE tyzden=? AND obchod=?",
                    (tyz, display_store),
                ).fetchone()[0]
                continue
            if unchanged_structural_failure(
                con,
                tyz,
                display_store,
                provenance.source_fingerprint,
                failure_identity=failure_identity,
            ):
                suppressed.append(store)
                continue
        stores_to_collect.append(store)

    if not stores_to_collect:
        n = con.execute(
            "SELECT COUNT(*) c FROM akcie WHERE tyzden=?", (tyz,)
        ).fetchone()["c"]
        staged_ok = [
            row[0].lower()
            for row in con.execute(
                "SELECT obchod FROM zber_staging_stav "
                "WHERE tyzden=? AND stav='ok' ORDER BY obchod",
                (tyz,),
            ).fetchall()
        ]
        con.close()
        log("[SUMMARY] " + json.dumps(
            {
                "tyzden": tyz,
                "ok": free_collected,
                "fail": failures,
                "structural_fail": structural_failures,
                "akcie": free_total,
                "staged_ok": staged_ok,
                "reused": reusable_stores,
                "suppressed": suppressed,
                "busy": busy,
                "promotion": "waiting_receipt",
                "active_akcie": n,
            },
            ensure_ascii=False, sort_keys=True,
        ))
        log(
            f"[WAIT] Týždeň {tyz}: staging je zachovaný; aktívne dáta "
            "sa nemenili a čakajú na overený bloček."
        )
        _exit_on_incomplete_collection(failures, structural_failures, suppressed)
        return

    budget_purpose = collection_budget_purpose(con, tyz, stores_to_collect)
    # Najprv over dostatočnú štartovaciu rezervu, až potom zaber jeden z mála
    # týždenných pokusov. Tak sa cielená obnova Tesca a Lidla môže po polnoci
    # sama rozbehnúť s čerstvým denným rozpočtom namiesto zlyhania tesne pred
    # cieľom a spálenia posledného povoleného behu.
    try:
        naklady.skontroluj(
            con,
            budget_purpose,
            odhad_eur=0.0,
            rezervovane_eur=MIN_START_BUDGET_PER_STORE_EUR * len(stores_to_collect),
            kontroluj_kredit=False,
        )
    except naklady.KreditVycerpany as odmietnutie:
        con.close()
        raise SystemExit(f"Zber zastavený — KREDIT_VYCERPANY: {odmietnutie}") from None
    except naklady.RozpocetVycerpany as odmietnutie:
        con.close()
        raise SystemExit(f"Zber odkladám — {odmietnutie}") from None

    run_owner = secrets.token_hex(16)
    import anthropic

    # Vision beh je najdrahšia operácia v celej appke (~0,37 € za obchod). Miesto
    # v týždennom počte behov sa berie EŠTE PRED prvým volaním — vďaka tomu je
    # rozbehnutá slučka štrukturálne nemožná, nie iba nepravdepodobná. Presne
    # toto chýbalo, keď dozorca 12× po sebe zaplatil za ten istý márny beh.
    try:
        raw_client = anthropic.Anthropic(
            api_key=load_key(), timeout=180.0, max_retries=1
        )
    except BaseException:
        con.close()
        raise
    # Cez strážený klient sa nedá zavolať model bez zaúčtovania a bez stropu.
    client = guarded_client(
        con,
        raw_client,
        budget_purpose,
    )
    total, collected = free_total, list(free_collected)
    held_claims = set()
    run_reserved = False
    run_cost_marker = None
    try:
        for store in stores_to_collect:
            prepared = prepared_by_store[store]
            if not claim_store_collection(
                con,
                tyz,
                store.capitalize(),
                run_owner,
                prepared.provenance.source_fingerprint,
            ):
                busy.append(store)
                continue
            held_claims.add(store)
            if staged_store_problem(
                con,
                tyz,
                store.capitalize(),
                today=today,
                expected_fingerprint=prepared.provenance.source_fingerprint,
            ) is None:
                clear_stale_stage_failure(con, tyz, store.capitalize())
                reusable_stores.append(store)
                release_store_claim(con, tyz, store.capitalize(), run_owner)
                held_claims.remove(store)
                continue
            if not run_reserved:
                try:
                    run_cost_marker = con.execute(
                        "SELECT COALESCE(MAX(id), 0) FROM naklady"
                    ).fetchone()[0]
                    naklady.rezervuj_beh(con, budget_purpose)
                except naklady.RozpocetVycerpany as odmietnutie:
                    release_store_claim(con, tyz, store.capitalize(), run_owner)
                    held_claims.remove(store)
                    if getattr(odmietnutie, "kod", None) == naklady.KOD_BEHY:
                        # Stabilná značka pre dozorcu: do pondelka nič
                        # neuspeje, hodinové pokusy by len klamali v notifikácii.
                        log(f"ZBER_BEHY_VYCERPANE: {odmietnutie}")
                    raise SystemExit(f"Zber nespúšťam — {odmietnutie}")
                run_reserved = True
            try:
                store_client = lease_renewing_client(
                    con,
                    client,
                    tyz,
                    store.capitalize(),
                    run_owner,
                    prepared.provenance.source_fingerprint,
                )
                if not renew_store_claim(
                    con,
                    tyz,
                    store.capitalize(),
                    run_owner,
                    prepared.provenance.source_fingerprint,
                ):
                    raise RuntimeError("collection lease was lost before collection")
                akcie = zbieraj(store_client, store, prepared)
                if not renew_store_claim(
                    con,
                    tyz,
                    store.capitalize(),
                    run_owner,
                    prepared.provenance.source_fingerprint,
                ):
                    raise RuntimeError("collection lease was lost before staging")
                stage_store_collection(
                    con,
                    tyz,
                    store.capitalize(),
                    akcie,
                    owner=run_owner,
                    provenance=prepared.provenance,
                )
            except naklady.KreditVycerpany as odmietnutie:
                # API odmietlo request EŠTE PRED prácou — nespotreboval sa ani
                # token, takže zabraté miesto v týždennom počte behov patrí
                # späť. Inak by zbierač po dobití kreditu ostal zablokovaný do
                # konca týždňa za behy, ktoré nikdy nebežali (incident 24. 8.).
                if not _run_spent(con, run_cost_marker, budget_purpose):
                    naklady.uvolni_beh(con, budget_purpose)
                    run_reserved = False
                log(f"[ERROR] {store}: {odmietnutie}")
                raise SystemExit(
                    f"Zber zastavený — KREDIT_VYCERPANY: {odmietnutie}"
                ) from None
            except ValueError as exc:
                failures.append(store)
                structural_failures.append(store)
                record_stage_failure(
                    con,
                    tyz,
                    store.capitalize(),
                    str(exc)[:300],
                    owner=run_owner,
                    attempted_provenance=prepared_by_store[store].provenance,
                    structural=True,
                    failure_identity=structural_failure_identity(
                        store.capitalize(), prepared_by_store[store].provenance
                    ),
                )
                log(f"[ERROR] {store}: zber zlyhal ({exc})")
                continue
            except Exception as exc:
                failures.append(store)
                record_stage_failure(
                    con,
                    tyz,
                    store.capitalize(),
                    str(exc)[:300],
                    owner=run_owner,
                    attempted_provenance=prepared_by_store[store].provenance,
                    structural=False,
                )
                log(f"[ERROR] {store}: dočasný zber zlyhal ({exc})")
                continue
            finally:
                if store in held_claims:
                    release_store_claim(con, tyz, store.capitalize(), run_owner)
                    held_claims.remove(store)
            total += len(akcie)
            collected.append(store)
        if (
            run_reserved
            and failures
            and not structural_failures
            and not _run_spent(con, run_cost_marker, budget_purpose)
        ):
            # Všetky zlyhania boli dočasné a beh nezaplatil ani jedno volanie
            # (napr. API bolo celý čas preťažené). Miesto v týždennom strope
            # patrí späť, inak by tri dočasné výpadky v jedno ráno zablokovali
            # zber až do pondelka.
            naklady.uvolni_beh(con, budget_purpose)
            run_reserved = False
            log("[INFO] beh nič nestál — miesto v týždennom strope vraciam")
        n = con.execute("SELECT COUNT(*) c FROM akcie WHERE tyzden=?", (tyz,)).fetchone()["c"]
        staged_ok = [
            row[0].lower()
            for row in con.execute(
                "SELECT obchod FROM zber_staging_stav WHERE tyzden=? AND stav='ok' ORDER BY obchod",
                (tyz,),
            ).fetchall()
        ]
    finally:
        for store in list(held_claims):
            release_store_claim(con, tyz, store.capitalize(), run_owner)
        con.close()
    # Strojovo čitateľný súhrn: dozorca sa nesmie spoliehať na počet riadkov,
    # dva zdravé obchody ho vždy prevýšia a tretí sa už nikdy nedozberá.
    log("[SUMMARY] " + json.dumps(
        {
            "tyzden": tyz,
            "ok": collected,
            "fail": failures,
            "structural_fail": structural_failures,
            "akcie": total,
            "staged_ok": staged_ok,
            "reused": reusable_stores,
            "suppressed": suppressed,
            "busy": busy,
            "promotion": "waiting_receipt",
            "active_akcie": n,
        },
        ensure_ascii=False, sort_keys=True))
    _exit_on_incomplete_collection(failures, structural_failures, suppressed)
    log(
        f"[WAIT] Týždeň {tyz}: {total} akcií je v stagingu; aktívne "
        "dáta sa nemenili a čakajú na overený bloček."
    )


def _exit_on_incomplete_collection(failures, structural_failures, suppressed):
    """Neúplný týždeň nikdy nesmie skončiť ako úspech.

    Potlačený obchod (nezmenená štrukturálna chyba) je stále chýbajúci obchod:
    dozorca ho musí vidieť ako štrukturálne zlyhanie s upozornením, nie ako
    „zbierač OK“, inak by týždeň potichu ostal bez jedného reťazca.
    """
    incomplete = list(failures) + [s for s in suppressed if s not in failures]
    if not incomplete:
        return
    transient = [s for s in failures if s not in structural_failures]
    if not transient:
        log("ZBER_STRUKTURALNY: všetky neúspešné obchody zlyhali "
            "na rovnakej validácii vstupu alebo extrakcie")
    raise SystemExit(f"Zber zlyhal pre obchody: {', '.join(incomplete)}")


# ---------------------------------------------------------------- denná kontrola
# Dozorca ráno overí, či obchod počas týždňa nezmenil leták (nový leták skôr,
# iné dátumy platnosti, opravené ceny Kauflandu). Kontrola je bezplatná: číta
# iba oficiálny popis letáku, nie obrázky cez AI. Pri zhode sa nič nedeje.


def _current_facts(offers, today):
    day = today.isoformat()
    facts = set()
    for offer in offers:
        valid_from = str(offer.get("valid_from") or "")
        valid_to = str(offer.get("valid_to") or "")
        if valid_from <= day <= valid_to:
            facts.add((
                str(offer.get("nazov") or "").strip().casefold(),
                round(float(offer.get("cena") or 0), 2),
                valid_from,
                valid_to,
            ))
    return facts


def _active_leaflet(con, week, display_store):
    """(source_url, valid_from, valid_to) zverejneného letáku obchodu."""
    status = con.execute(
        "SELECT valid_from, valid_to FROM zber_stav "
        "WHERE tyzden=? AND obchod=? AND stav='ok'",
        (week, display_store),
    ).fetchone()
    urls = {
        row[0] for row in con.execute(
            "SELECT DISTINCT source_url FROM akcie WHERE tyzden=? AND obchod=?",
            (week, display_store),
        ).fetchall()
    }
    if status is None or len(urls) != 1:
        return None
    return (urls.pop(), status[0], status[1])


def check_source_changes(today=None):
    """Porovnaj zverejnené letáky s aktuálnym oficiálnym zdrojom.

    Vráti {"changed": [...], "restaged": [...], "unchanged": [...], "unknown": [...]}.
    ``changed`` treba znova prečítať (Tesco, Lidl); ``restaged`` už má nové
    dáta v stagingu (Kaufland je zadarmo). ``unknown`` = zdroj sa nedal overiť,
    zverejnené dáta ostávajú.
    """
    today = today or business_day()
    week = (today - datetime.timedelta(days=today.weekday())).isoformat()
    result = {"changed": [], "restaged": [], "unchanged": [], "unknown": []}
    con = db()
    try:
        try:
            offers = official_kaufland_offers(today=today)
            active = [
                dict(row) for row in con.execute(
                    "SELECT * FROM akcie WHERE tyzden=? AND obchod='Kaufland'",
                    (week,),
                ).fetchall()
            ]
            current = _current_facts(offers, today)
            active_current = _current_facts(active, today)
            if current == active_current and current:
                result["unchanged"].append("kaufland")
            elif not current:
                # Sviatočná medzera: dnes nič neplatí ani v zdroji, ani v
                # zverejnených dátach. Ak zdroj už ukazuje najbližší budúci
                # leták, pripravíme ho s pôvodnou platnosťou. Keď ešte platia
                # dnešné zverejnené akcie, ostanú — nový leták počká na svoj deň.
                upcoming_starts = {
                    str(offer.get("valid_from") or "")
                    for offer in offers
                    if str(offer.get("valid_from") or "") > today.isoformat()
                }
                if (
                    not active_current
                    and upcoming_starts
                    and len(offers) >= MIN_VERIFIED_OFFERS_PER_STORE
                ):
                    stage_store_collection(
                        con, week, "Kaufland", offers,
                        provenance=_collection_provenance(offers),
                    )
                    result["restaged"].append("kaufland")
                else:
                    result["unchanged"].append("kaufland")
            elif len(current) < MIN_VERIFIED_OFFERS_PER_STORE:
                # Prehľad už ukazuje najmä budúci leták — dnešné akcie ostávajú,
                # nový leták prevezme bežný zber v deň jeho platnosti.
                result["unchanged"].append("kaufland")
            else:
                stage_store_collection(
                    con, week, "Kaufland", offers,
                    provenance=_collection_provenance(offers),
                )
                result["restaged"].append("kaufland")
        except Exception as exc:  # zverejnené dáta ostávajú, skúsi sa zajtra
            log(f"[WARN] kaufland: dennú kontrolu sa nepodarilo urobiť ({type(exc).__name__})")
            result["unknown"].append("kaufland")

        for store in ("tesco", "lidl"):
            try:
                _pages, manifest = store_pages(store, today=today)
                if not manifest:
                    raise ValueError("oficiálny leták nie je dostupný")
                zapis_do_kalendara(con, store.capitalize(), manifest, today)
                current = (
                    manifest["source_url"], manifest["valid_from"], manifest["valid_to"]
                )
                if _active_leaflet(con, week, store.capitalize()) == current:
                    result["unchanged"].append(store)
                else:
                    log(
                        f"[INFO] {store}: leták sa zmenil — {current[0]} "
                        f"({current[1]} – {current[2]})"
                    )
                    result["changed"].append(store)
            except Exception as exc:
                log(f"[WARN] {store}: dennú kontrolu sa nepodarilo urobiť ({type(exc).__name__})")
                result["unknown"].append(store)
    finally:
        con.close()
    return result


# ------------------------------------------------- kalendár a predčítanie letákov
# Lidl a Tesco čítame platene (Vision). Nový leták zverejňujú pár dní pred
# začiatkom platnosti, takže ho prečítame vopred a v deň platnosti ho len
# zverejníme. Kaufland je zadarmo z oficiálneho prehľadu, predčítanie netreba.
PREDCITANIE_OBCHODY = ("lidl", "tesco")
PREDCITANIE_DNI = 7          # ako ďaleko dopredu hľadáme ohlásený leták
PREDCITANIE_MAX_POKUSOV = 2  # platené pokusy o jeden leták


def _identita_letaku(manifest):
    return manifest.get("source_identity") or manifest.get("source_url")


def zapis_do_kalendara(con, store, manifest, today):
    """Zapíš, že obchod zverejnil leták s danou platnosťou. Nikdy nezhodí zber."""
    try:
        identita = _identita_letaku(manifest or {})
        valid_from = manifest.get("valid_from") if manifest else None
        valid_to = manifest.get("valid_to") if manifest else None
        if not identita or not valid_from or not valid_to:
            return
        day = today.isoformat()
        with con:
            con.execute(
                """INSERT INTO letaky_kalendar
                     (obchod, identita, valid_from, valid_to, source_url,
                      prvy_raz_videny, naposledy_videny, updated)
                   VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(obchod, identita, valid_from, valid_to) DO UPDATE SET
                     naposledy_videny=excluded.naposledy_videny,
                     source_url=COALESCE(excluded.source_url, source_url)""",
                (store, identita, valid_from, valid_to,
                 manifest.get("source_url"), day, day),
            )
    except Exception as exc:
        log(f"[WARN] {store.lower()}: kalendár letákov sa nepodarilo zapísať ({type(exc).__name__})")


def stage_prefetched_leaflet(con, week, store, provenance):
    """Zverejni vopred prečítaný leták bez plateného čítania. True = hotovo."""
    try:
        row = con.execute(
            """SELECT offers_json FROM letaky_kalendar
               WHERE obchod=? AND stav='precitany' AND source_fingerprint=?
                 AND collector_kind=? AND valid_from=? AND valid_to=?
               ORDER BY updated DESC LIMIT 1""",
            (store, provenance.source_fingerprint, provenance.collector_kind,
             provenance.valid_from, provenance.valid_to),
        ).fetchone()
    except sqlite3.Error:
        return False
    if row is None or not row[0]:
        return False
    try:
        offers = json.loads(row[0])
        stage_store_collection(con, week, store, offers, provenance=provenance)
    except Exception as exc:
        if con.in_transaction:
            con.rollback()
        log(f"[WARN] {store.lower()}: vopred prečítaný leták sa nedal použiť ({exc})")
        return False
    log(f"[OK] {store}: leták bol prečítaný vopred — pripravený bez ďalšieho čítania")
    return True


def _ohlasene_letaky(store, today, days):
    """Letáky obchodu, ktoré už sú zverejnené, ale začnú platiť až neskôr."""
    found = {}
    for offset in range(1, days + 1):
        day = today + datetime.timedelta(days=offset)
        try:
            pages, manifest = store_pages(store, today=day)
        except Exception as exc:
            log(f"[INFO] {store}: leták platný {day} zatiaľ nie je dostupný ({type(exc).__name__})")
            continue
        if not pages or not manifest:
            continue
        valid_from = str(manifest.get("valid_from") or "")
        if not valid_from or valid_from <= today.isoformat():
            continue  # už platí — rieši ho bežný zber
        key = (_identita_letaku(manifest), valid_from, manifest.get("valid_to"))
        if key[0] and key not in found:
            found[key] = (day, manifest)
    return found


def _kalendar_riadok(con, store, key):
    return con.execute(
        """SELECT stav, pokusy FROM letaky_kalendar
           WHERE obchod=? AND identita=? AND valid_from=? AND valid_to=?""",
        (store, *key),
    ).fetchone()


def _uloz_vysledok_predcitania(con, store, key, **fields):
    assignments = ", ".join(f"{name}=?" for name in fields)
    with con:
        con.execute(
            f"""UPDATE letaky_kalendar SET {assignments}, updated=CURRENT_TIMESTAMP
                WHERE obchod=? AND identita=? AND valid_from=? AND valid_to=?""",
            (*fields.values(), store, *key),
        )


def nepripravene_zajtra(con, today):
    """Obchody, ktorým by zajtra mohol chýbať leták: [(obchod, dôvod)]."""
    tomorrow = (today + datetime.timedelta(days=1)).isoformat()
    week = (today - datetime.timedelta(days=today.weekday())).isoformat()
    problems = []
    for store in PREDCITANIE_OBCHODY:
        display = store.capitalize()
        rows = con.execute(
            """SELECT stav FROM letaky_kalendar
               WHERE obchod=? AND valid_from > ? AND valid_from <= ?""",
            (display, today.isoformat(), tomorrow),
        ).fetchall()
        if rows:
            if not any(row[0] == "precitany" for row in rows):
                problems.append((store, "neprecitany"))
            continue
        active = con.execute(
            "SELECT valid_to FROM zber_stav WHERE tyzden=? AND obchod=? AND stav='ok'",
            (week, display),
        ).fetchone()
        if active is not None and active[0] == today.isoformat():
            # Zverejnený leták dnes končí a nový obchod ešte neohlásil.
            problems.append((store, "neohlaseny"))
    return problems


def prefetch_upcoming_leaflets(today=None, days=PREDCITANIE_DNI):
    """Nájdi ohlásené budúce letáky, zapíš ich do kalendára a prečítaj vopred."""
    today = today or business_day()
    result = {"precitane": [], "pripravene": [], "zlyhane": [], "nepripravene_zajtra": []}
    con = db()
    try:
        pending = []
        for store in PREDCITANIE_OBCHODY:
            display = store.capitalize()
            for key, (day, manifest) in _ohlasene_letaky(store, today, days).items():
                zapis_do_kalendara(con, display, manifest, today)
                log(f"[KALENDAR] {store}: leták {key[1]} – {key[2]} je ohlásený")
                row = _kalendar_riadok(con, display, key)
                if row is not None and row[0] == "precitany":
                    result["pripravene"].append(store)
                elif row is not None and int(row[1] or 0) >= PREDCITANIE_MAX_POKUSOV:
                    result["zlyhane"].append(store)
                else:
                    pending.append((store, day, key))
        if pending:
            _predcitaj(con, pending, result)
        result["nepripravene_zajtra"] = [
            f"{store}:{reason}" for store, reason in nepripravene_zajtra(con, today)
        ]
    finally:
        con.close()
    return result


def _predcitaj(con, pending, result):
    purpose = "zber_letakov"
    # Najbližší začiatok platnosti má prednosť, keď rozpočet nestačí na všetko.
    pending = sorted(pending, key=lambda item: item[2][1])
    deferred = []
    try:
        guard_known_credit_before_source_download(con)
        while True:
            try:
                naklady.skontroluj(
                    con, purpose, odhad_eur=0.0,
                    rezervovane_eur=MIN_START_BUDGET_PER_STORE_EUR * len(pending),
                    kontroluj_kredit=False,
                )
                break
            except naklady.KreditVycerpany:
                raise
            except naklady.RozpocetVycerpany:
                if len(pending) <= 1:
                    raise
                # Menší počet letákov stále dodržiava rovnaké rozpočtové stropy.
                deferred.append(pending[-1])
                pending = pending[:-1]
    except (SystemExit, naklady.RozpocetVycerpany, naklady.KreditVycerpany) as refusal:
        log(f"[WARN] predčítanie odkladám — {refusal}")
        result["zlyhane"].extend(store for store, _, _ in pending + deferred)
        return
    if deferred:
        log("[WARN] rozpočet nestačí na všetky letáky — neskoršie predčítanie odkladám")
        result["zlyhane"].extend(store for store, _, _ in deferred)
    import anthropic

    client = guarded_client(
        con,
        anthropic.Anthropic(api_key=load_key(), timeout=180.0, max_retries=1),
        purpose,
    )
    cost_marker = con.execute("SELECT COALESCE(MAX(id), 0) FROM naklady").fetchone()[0]
    try:
        naklady.rezervuj_beh(con, purpose)
    except naklady.RozpocetVycerpany as refusal:
        log(f"[WARN] predčítanie odkladám — {refusal}")
        result["zlyhane"].extend(store for store, _, _ in pending)
        return
    try:
        for store, day, key in pending:
            display = store.capitalize()
            try:
                prepared = prepare_store_collection(store, today=day)
            except Exception as exc:
                log(f"[WARN] {store}: ohlásený leták sa nedal pripraviť ({exc})")
                result["zlyhane"].append(store)
                continue
            provenance = prepared.provenance
            if (_identita_letaku(prepared.manifest), provenance.valid_from,
                    provenance.valid_to) != key:
                cleanup = getattr(prepared.page_bytes, "cleanup", None)
                if cleanup is not None:
                    cleanup()
                log(f"[WARN] {store}: ohlásený leták sa medzitým zmenil — skúsim neskôr")
                result["zlyhane"].append(store)
                continue
            _uloz_vysledok_predcitania(
                con, display, key,
                pokusy=(int((_kalendar_riadok(con, display, key) or (None, 0))[1] or 0) + 1),
            )
            try:
                offers = zbieraj(client, store, prepared)
                target_week = (
                    datetime.date.fromisoformat(key[1])
                    - datetime.timedelta(days=datetime.date.fromisoformat(key[1]).weekday())
                ).isoformat()
                count = _unique_offer_count(target_week, offers)
                if count < MIN_VERIFIED_OFFERS_PER_STORE:
                    raise ValueError(
                        f"iba {count} overených akcií; minimum je {MIN_VERIFIED_OFFERS_PER_STORE}"
                    )
            except naklady.KreditVycerpany as refusal:
                log(f"[ERROR] {store}: predčítanie zastavené — {refusal}")
                result["zlyhane"].append(store)
                break
            except Exception as exc:
                _uloz_vysledok_predcitania(con, display, key, stav="chyba", chyba=str(exc)[:300])
                log(f"[ERROR] {store}: predčítanie letáku {key[1]} – {key[2]} zlyhalo ({exc})")
                result["zlyhane"].append(store)
                continue
            _uloz_vysledok_predcitania(
                con, display, key,
                stav="precitany",
                source_fingerprint=provenance.source_fingerprint,
                collector_kind=provenance.collector_kind,
                pocet=count,
                offers_json=json.dumps(offers, ensure_ascii=False, default=str),
                chyba=None,
            )
            log(f"[OK] {store}: leták {key[1]} – {key[2]} prečítaný vopred ({count} akcií)")
            result["precitane"].append(store)
    finally:
        if not _run_spent(con, cost_marker, purpose):
            naklady.uvolni_beh(con, purpose)


def prefetch_main():
    result = prefetch_upcoming_leaflets()
    log("[PREDCITANIE] " + json.dumps(result, ensure_ascii=False, sort_keys=True))
    print("PRECITANE_LETAKY=" + " ".join(result["precitane"]), flush=True)
    print("NEPRIPRAVENE_ZAJTRA=" + " ".join(result["nepripravene_zajtra"]), flush=True)


def kalendar_main():
    con = db()
    try:
        rows = con.execute(
            """SELECT obchod, valid_from, valid_to, stav, pocet, prvy_raz_videny,
                      naposledy_videny, chyba
               FROM letaky_kalendar ORDER BY valid_from DESC, obchod LIMIT 40"""
        ).fetchall()
    finally:
        con.close()
    for row in rows:
        obchod, od, do, stav, pocet, prvy, posledny, chyba = tuple(row)
        print(
            f"{obchod:9} {od} – {do}  {stav:10} akcií {pocet or '-':>4}  "
            f"videný {prvy} … {posledny}" + (f"  chyba: {chyba}" if chyba else ""),
            flush=True,
        )


def check_sources_main():
    result = check_source_changes()
    log("[ZDROJE] " + json.dumps(result, ensure_ascii=False, sort_keys=True))
    # Riadky pre dozorcu (bash): čo treba znova prečítať a čo je už pripravené.
    print("ZMENENE_ZDROJE=" + " ".join(result["changed"]), flush=True)
    print("PRIPRAVENE_ZDROJE=" + " ".join(result["restaged"]), flush=True)


def cli(argv=None):
    import argparse

    parser = argparse.ArgumentParser(
        description="Zozbieraj akcie zo všetkých letákov alebo iba zvolený obchod."
    )
    parser.add_argument(
        "--store", action="append", choices=STORES, dest="stores",
        help="opravný zber iba jedného obchodu; možno uviesť opakovane",
    )
    parser.add_argument(
        "--official-kaufland-only",
        action="store_true",
        help="bezplatný cielený zber z oficiálneho Kaufland prehľadu",
    )
    parser.add_argument(
        "--check-sources",
        action="store_true",
        help="bezplatná denná kontrola, či obchod nezmenil leták",
    )
    parser.add_argument(
        "--prefetch",
        action="store_true",
        help="nájdi ohlásené budúce letáky, zapíš ich do kalendára a prečítaj vopred",
    )
    parser.add_argument(
        "--kalendar",
        action="store_true",
        help="vypíš kalendár letákov (dátumy platnosti a stav predčítania)",
    )
    args = parser.parse_args(argv)
    if args.prefetch or args.kalendar:
        if args.stores or args.official_kaufland_only or args.check_sources or (
            args.prefetch and args.kalendar
        ):
            parser.error("--prefetch a --kalendar sa nekombinujú s inými režimami")
        prefetch_main() if args.prefetch else kalendar_main()
        return 0
    if args.check_sources:
        if args.stores or args.official_kaufland_only:
            parser.error("--check-sources sa nekombinuje s inými režimami")
        check_sources_main()
        return 0
    if args.official_kaufland_only:
        if args.stores:
            parser.error("--official-kaufland-only nemožno kombinovať s --store")
        official_kaufland_main()
        return 0
    main(args.stores)
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
