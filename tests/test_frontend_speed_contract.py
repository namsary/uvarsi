"""Čo musí platiť, aby sa appka aj landing otvorili rýchlo na mobilných dátach.

Rýchlosť je merateľná vlastnosť, nie dojem. Tento súbor stráži tri veci, ktoré
sa v praxi pokazia ako prvé:

  1. prvé vykreslenie nesmie čakať na cudziu doménu (fonty z Google),
  2. service worker musí naozaj ovládať /app, inak PWA nemá offline škrupinu,
  3. prenesené bajty nesmú ticho narásť späť.

Testy sú čisto v Pythone (prípadne cez node), aby bežali aj na Linuxe —
na rozdiel od tests/test_app_html_contract.py, ktorý potrebuje cscript.exe.
"""
import gzip
import json
import os
import posixpath
import re
import shutil
import subprocess
from pathlib import Path

import pytest


APP = Path("app/static/app.html")
LANDING = Path("index.html")
FONT_DIR = Path("app/static/fonts")
NODE = os.environ.get("UVARSI_NODE") or shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node runtime is not available")

PAGES = (APP, LANDING)

# Redizajn landingu (10/2026) zahodil kondenzovaný Anton: logo aj nadpisy sú
# v Manrope, bloček v IBM Plex Mono. Appka Anton zatiaľ používa. Landing ho
# preto nesmie ani deklarovať — bol by to zbytočne stiahnutý súbor.
# 30. 10. 2026: landing dostal priateľskejšie písmo Plus Jakarta Sans; appka
# ostáva na Manrope až do svojho redizajnu.
FAMILIES = {
    APP: ("Anton", "IBM Plex Mono", "Manrope"),
    LANDING: ("IBM Plex Mono", "Plus Jakarta Sans"),
}
TEXT_FAMILY = {APP: "Manrope", LANDING: "Plus Jakarta Sans"}
# Písma viditeľné hneď po načítaní: appka nadpis (Anton) a text, landing text
# a bloček v hero.
ABOVE_THE_FOLD = {
    APP: ("anton", "manrope"),
    LANDING: ("plusjakartasans", "ibmplexmono"),
}

# Slovenská diakritika z dizajnu — malé aj VEĽKÉ. Veľké písmená nie sú
# teoretické: .display má text-transform:uppercase, takže „ľahké" sa vykreslí
# ako „ĽAHKÉ" a chýbajúce Ľ by bolo vidieť na nadpise.
SLOVAK = "ľščťžýáíéôúäňóŕĺďĽŠČŤŽÝÁÍÉÔÚÄŇÓŔĹĎ"

THIRD_PARTY_FONT_HOSTS = ("fonts.googleapis.com", "fonts.gstatic.com")


def read(path):
    return path.read_text(encoding="utf-8")


def head_of(html):
    return html.split("</head>", 1)[0]


def local_render_blocking_stylesheets(page):
    stylesheets = []
    for tag in re.findall(r"<link\b[^>]*>", head_of(read(page))):
        if not re.search(r"\brel=[\"']stylesheet[\"']", tag):
            continue
        href = re.search(r"\bhref=[\"']([^\"']+)[\"']", tag)
        assert href, f"stylesheet bez href v {page}: {tag}"
        assert href.group(1).startswith("/"), f"stylesheet nie je lokálny: {tag}"
        stylesheets.append((href.group(1), repo_path_for_url(href.group(1))))
    return stylesheets


def font_faces(html):
    """Vráti (rodina, váha, [zdroje]) pre každé @font-face na stránke."""
    faces = []
    for block in re.findall(r"@font-face\s*\{[^}]*\}", html):
        family = re.search(r"font-family:\s*['\"]?([^;'\"]+)", block)
        weight = re.search(r"font-weight:\s*([^;]+)", block)
        faces.append((
            family.group(1).strip() if family else "",
            weight.group(1).strip() if weight else "",
            re.findall(r"url\(([^)]+)\)", block),
            block,
        ))
    return faces


def repo_path_for_url(url):
    """Mapovanie verejnej adresy na súbor v repozitári (podľa Caddy blokov).

    /static/*  obsluhuje uvicorn z app/static/, všetko ostatné je koreň webu,
    kam sa nasadzuje index.html.
    """
    path = url.split("?", 1)[0]
    if path.startswith("/static/"):
        return Path("app") / path.lstrip("/")
    return Path(path.lstrip("/"))


# ------------------------------------------------------------------ fonty
@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_first_paint_never_waits_for_a_third_party_font_origin(page):
    """Render-blocking CSS z fonts.googleapis.com = prvé písmeno až po cudzej doméne.

    Zároveň je to GDPR vec: každý návštevník posielal svoju IP Googlu.
    """
    html = read(page)
    for host in THIRD_PARTY_FONT_HOSTS:
        assert host not in html, (
            f"{page} stále siaha na {host} — prvé vykreslenie čaká na cudziu doménu"
        )


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_every_font_is_declared_and_served_from_our_own_origin(page):
    html = read(page)
    faces = font_faces(html)
    families = {family for family, _, _, _ in faces}

    for needed in FAMILIES[page]:
        assert needed in families, f"{page} používa {needed}, musí ho aj sama servírovať"
    assert families <= set(FAMILIES[page]), (
        f"{page} deklaruje písmo, ktoré nepoužíva: {sorted(families - set(FAMILIES[page]))}"
    )

    assert faces, "žiadne @font-face — dizajn by spadol na systémové písmo"
    for family, _, sources, block in faces:
        assert "font-display:swap" in block.replace(" ", ""), (
            f"{family}: bez font-display:swap je text neviditeľný, kým sa font sťahuje"
        )
        assert sources, f"{family}: @font-face bez zdroja"
        for source in sources:
            url = source.strip("'\"")
            assert url.startswith("/static/fonts/"), (
                f"{family}: {url} nie je z nášho pôvodu"
            )
            assert repo_path_for_url(url).is_file(), (
                f"{family}: {url} nie je v repozitári — nasadenie by ho neprenieslo"
            )


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_declared_weights_cover_every_weight_the_design_uses(page):
    """Textové písmo 400/600/800 a IBM Plex Mono 400/600 — inak prehliadač písmo falšuje."""
    html = read(page)
    covered = {}
    for family, weight, _, _ in font_faces(html):
        numbers = [int(n) for n in re.findall(r"\d+", weight)] or [400]
        low, high = min(numbers), max(numbers)
        covered.setdefault(family, set()).update(
            w for w in (400, 500, 600, 700, 800, 900) if low <= w <= high
        )

    assert {400, 600, 800} <= covered.get(TEXT_FAMILY[page], set())
    assert {400, 600} <= covered.get("IBM Plex Mono", set())
    if "Anton" in FAMILIES[page]:
        assert 400 in covered.get("Anton", set())


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_the_two_fonts_visible_above_the_fold_are_preloaded(page):
    """Písma z prvej obrazovky sa načítajú hneď, nie až po layoute.

    Appka: Anton (nadpisy, logo) a Manrope (text). Landing: Manrope (text,
    logo, nadpis) a IBM Plex Mono (bloček v hero).
    """
    head = head_of(read(page))
    preloads = re.findall(r"<link[^>]+rel=[\"']preload[\"'][^>]*>", head)
    hrefs = " ".join(preloads)

    for font in ABOVE_THE_FOLD[page]:
        assert font in hrefs, f"{font} je viditeľný hneď po načítaní — patrí do preloadu"
    for tag in preloads:
        assert 'as="font"' in tag and "crossorigin" in tag, (
            "preload fontu bez as=font a crossorigin sťahuje súbor dvakrát: " + tag
        )


def test_shipped_font_files_are_real_woff2_and_stay_small():
    files = sorted(FONT_DIR.glob("*.woff2"))
    assert files, "žiadne self-hostované fonty v app/static/fonts/"

    total = 0
    for path in files:
        data = path.read_bytes()
        assert data[:4] == b"wOF2", f"{path.name} nie je woff2"
        total += len(data)

    # Google dnes posiela 8 unikátnych súborov = 147 928 B (latin + latin-ext).
    # Strop platí pre to, čo si stiahne jedna stránka: landing (Plus Jakarta
    # Sans) a appka (Manrope, Anton) zdieľajú iba IBM Plex Mono.
    for page in PAGES:
        urls = {src for _, _, sources, _ in font_faces(read(page)) for src in sources}
        page_total = sum(
            (FONT_DIR / url.strip("\x27\"").rsplit("/", 1)[-1]).stat().st_size for url in urls
        )
        assert page_total <= 90_000, (
            f"{page.name} sťahuje {page_total} B písiem; strop je 90 000 B"
        )
    assert total <= 110_000, f"fonty v repozitári narástli na {total} B"
    assert len(files) <= 5, f"{len(files)} súborov = {len(files)} spojení navyše"


def test_self_hosted_fonts_really_contain_the_slovak_diacritics():
    """Subsetovanie je tichý zabijak: font sa načíta, ale ľ/š/č chýbajú."""
    pytest.importorskip("fontTools", reason="fontTools is not installed")
    from fontTools.ttLib import TTFont

    files = sorted(FONT_DIR.glob("*.woff2"))
    assert files
    for path in files:
        cmap = TTFont(path).getBestCmap()
        missing = [c for c in SLOVAK if ord(c) not in cmap]
        assert not missing, f"{path.name} nemá znaky: {''.join(missing)}"
        assert ord("€") in cmap, f"{path.name} nemá €, a celá appka je o cenách"


def test_the_font_licence_ships_with_the_fonts():
    licence = FONT_DIR / "LICENSE.txt"
    assert licence.is_file(), "OFL fonty sa nesmú šíriť bez licencie"
    text = read(licence)
    for family in ("Anton", "IBM Plex", "Manrope", "Plus Jakarta Sans"):
        assert family in text
    assert "SIL Open Font License" in text


# ------------------------------------------------------- service worker
def registered_worker(html):
    match = re.search(r"navigator\.serviceWorker\.register\(\s*['\"]([^'\"]+)['\"]", html)
    assert match, "appka musí registrovať service worker"
    return match.group(1)


def test_service_worker_scope_actually_covers_the_app():
    """Worker z /static/sw.js má scope /static/ — /app teda nikdy neovláda."""
    url = registered_worker(read(APP))
    scope = posixpath.dirname(url).rstrip("/") + "/"

    assert "/app".startswith(scope), (
        f"worker z {url} má scope {scope} a na /app nedosiahne"
    )
    assert repo_path_for_url(url).is_file(), (
        f"{url} nie je v repozitári — registrácia by na serveri spadla na 404"
    )


def test_the_old_static_scoped_worker_is_unregistered_on_upgrade():
    html = read(APP)
    assert "getRegistrations" in html, (
        "starý worker z /static/sw.js ostane zaregistrovaný navždy, kým ho niekto nezruší"
    )
    assert "/static/sw.js" in html, "odregistrovať treba menovite starú cestu"


def worker_source():
    return read(repo_path_for_url(registered_worker(read(APP))))


def test_service_worker_never_answers_an_api_call_from_cache():
    """Ceny z letákov sa nesmú nikdy podávať zo zásoby — to je celý produkt."""
    source = worker_source()
    fetch_handler = source.split("addEventListener('fetch'", 1)[1]
    guard = fetch_handler.split("respondWith", 1)[0]

    assert "/api/" in guard, "API musí vypadnúť z cache ešte pred respondWith"


def test_service_worker_bypasses_public_seo_and_crawler_paths():
    source = worker_source()
    fetch_handler = source.split("addEventListener('fetch'", 1)[1]
    guard = fetch_handler.split("respondWith", 1)[0]

    for cesta in ("/co-varit-tento-tyzden", "/robots.txt", "/sitemap.xml"):
        assert cesta in guard, (
            f"{cesta} musí vypadnúť z workera pred respondWith, inak môže ostať starý týždeň"
        )


def test_service_worker_precaches_the_shell_and_the_fonts():
    source = worker_source()
    assert "'/app'" in source, "bez /app v cache nemá PWA offline škrupinu"

    app_fonts = {
        url.strip("'\"")
        for _, _, sources, _ in font_faces(read(APP))
        for url in sources
    }
    assert app_fonts
    for url in app_fonts:
        assert url in source, f"{url} chýba v predvyplnenej cache workera"


def test_service_worker_cache_name_changed_so_the_old_shell_is_dropped():
    source = worker_source()
    assert "uvarsi-v1" not in source, "stará cache by prežila a servírovala starú škrupinu"
    assert "uvarsi-v2" not in source, "po zmene SEO cache politiky treba aktivovať novú cache"
    assert "const CACHE = 'uvarsi-v6'" in source


def test_service_worker_skips_urls_with_a_query_string():
    """count.json?v=<čas> je zakaždým iná adresa — cache by rástla donekonečna."""
    source = worker_source()
    fetch_handler = source.split("addEventListener('fetch'", 1)[1]
    # Jediná výnimka je škrupina /app (napr. /app?registracia), ktorá sa
    # ukladá vždy pod kľúčom „/app“; všetko ostatné s ?query cache obchádza.
    cached_branches = fetch_handler.split("startsWith(FONTS)", 1)[0]
    assert "url.search" in cached_branches.split("networkFirstShell", 1)[1]


SW_HARNESS = """
// Minimálny ServiceWorkerGlobalScope: cache v pamäti a sieť, ktorú vieme vypnúť.
const store = new Map();
let networkUp = true;
const fetched = [];
function Res(body) { return {body, ok: true, clone() { return Res(body); }}; }
const cache = {
  put: async (req, res) => { store.set(String(req.url || req), res); },
  add: async (url) => { if (!networkUp) throw new Error('offline'); store.set(url, Res('net:' + url)); },
  match: async (req) => store.get(String(req.url || req))
};
const caches = {
  open: async () => cache,
  match: async (req) => store.get(String(req.url || req)),
  keys: async () => ['uvarsi-v1'],
  delete: async () => true
};
async function fetch(req) {
  const url = String(req.url || req);
  fetched.push(url);
  if (!networkUp) throw new Error('offline');
  return Res('net:' + url);
}
const handlers = {};
const self = {
  location: {origin: 'https://uvar.si'},
  addEventListener: (type, fn) => { handlers[type] = fn; },
  skipWaiting: async () => {},
  clients: {claim: async () => {}},
  registration: {unregister: async () => {}}
};
async function dispatch(type, extra) {
  let waited = null, answered = null;
  const event = Object.assign({
    waitUntil: p => { waited = p; },
    respondWith: p => { answered = p; }
  }, extra);
  await handlers[type](event);
  if (waited) await waited;
  return answered === null ? null : await answered;
}
const request = (url) => ({url: 'https://uvar.si' + url, method: 'GET'});
"""


@needs_node
def test_service_worker_behaviour_offline_shell_and_always_fresh_prices(tmp_path):
    """Naozaj spustený worker: škrupina offline, ceny nikdy zo zásoby."""
    script = tmp_path / "sw-behaviour.js"
    script.write_text(
        SW_HARNESS
        + "\n(async () => {\n"
        + worker_source()
        + """
  await dispatch('install');
  if (!store.has('/app')) process.exit(1);                       // škrupina v cache
  if (!store.has('/static/manifest.json')) process.exit(2);

  // 1. API sa workera vôbec netýka — prehliadač ide rovno na sieť.
  if (await dispatch('fetch', {request: request('/api/plan')}) !== null) process.exit(3);
  if (await dispatch('fetch', {request: request('/api/me')}) !== null) process.exit(4);
  // 2. Adresy s ?query worker neukladá.
  if (await dispatch('fetch', {request: {url: 'https://uvar.si/count.json?v=9', method: 'GET'}}) !== null) process.exit(6);
  if (await dispatch('fetch', {request: request('/co-varit-tento-tyzden')}) !== null) process.exit(14);
  if (await dispatch('fetch', {request: request('/robots.txt')}) !== null) process.exit(15);
  if (await dispatch('fetch', {request: request('/sitemap.xml')}) !== null) process.exit(16);
  // 3. POST sa nikdy nezachytáva.
  if (await dispatch('fetch', {request: {url: 'https://uvar.si/app', method: 'POST'}}) !== null) process.exit(7);
  // 4. Cudzí pôvod (napr. MailerLite) necháme tak.
  if (await dispatch('fetch', {request: {url: 'https://assets.mailerlite.com/x', method: 'GET'}}) !== null) process.exit(8);

  // 5. Offline: /app musí prísť z cache, inak PWA nemá škrupinu.
  store.set('https://uvar.si/app', Res('shell'));
  store.set('https://uvar.si/static/fonts/f.woff2', Res('font'));
  networkUp = false;
  const shell = await dispatch('fetch', {request: request('/app')});
  if (!shell || shell.body !== 'shell') process.exit(9);
  // 6. Font s odtlačkom v názve je nemenný — z cache a bez siete.
  fetched.length = 0;
  const font = await dispatch('fetch', {request: request('/static/fonts/f.woff2')});
  if (!font || font.body !== 'font') process.exit(10);
  if (fetched.length !== 0) process.exit(11);

  // 6b. Offline: CTA z landingu (/app?registracia) dostane škrupinu, nie chybu prehliadača.
  const registration = await dispatch('fetch', {request: request('/app?registracia')});
  if (!registration || !String(registration.body).includes('/app')) process.exit(17);

  // 7. Online: škrupina je network-first, aby rollout flagu neostal v starej cache.
  networkUp = true;
  fetched.length = 0;
  const again = await dispatch('fetch', {request: request('/app')});
  if (!again || again.body !== 'net:https://uvar.si/app') process.exit(12);
  if (fetched.indexOf('https://uvar.si/app') === -1) process.exit(13);
  process.exit(0);
})().catch(e => { console.error(e); process.exit(99); });
""",
        encoding="utf-8",
    )
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True)

    assert result.returncode == 0, f"exit {result.returncode}\n{result.stdout}{result.stderr}"


@needs_node
def test_offline_app_precaches_every_render_blocking_local_stylesheet(tmp_path):
    stylesheet_urls = [url for url, _path in local_render_blocking_stylesheets(APP)]
    script = tmp_path / "sw-offline-critical-styles.js"
    script.write_text(
        SW_HARNESS
        + "\n(async () => {\n"
        + worker_source()
        + "\n  await dispatch('install');\n"
        + f"  const required={json.dumps(stylesheet_urls)};\n"
        + "  if(required.some(url=>!store.has(url))) process.exit(23);\n"
        + "  process.exit(0);\n"
        + "})().catch(error=>{console.error(error);process.exit(99)});\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [NODE, str(script)], capture_output=True, text=True, encoding="utf-8"
    )

    assert result.returncode == 0, result.stdout + result.stderr


# ------------------------------------------------------------- štart appky
@needs_node
def test_profile_and_plan_are_requested_at_the_same_time_not_one_after_the_other(tmp_path):
    """Dve volania za sebou = dve obrátky k serveru, kým je obrazovka prázdna."""
    html = read(APP)
    match = re.search(r"function startupRequests\(request\) \{.*?\n\}", html, re.S)
    assert match, "štart musí mať jedno miesto, kde sa spúšťajú obe požiadavky"

    script = tmp_path / "startup-parallel.js"
    script.write_text(
        match.group(0)
        + """
var calls = [], resolvers = [];
function request(url) {
  calls.push(url);
  return new Promise(function (resolve) { resolvers.push(resolve); });
}
var started = startupRequests(request);
// Obe volania musia byť vonku EŠTE PREDTÝM, než ktorékoľvek doletí naspäť.
if (calls.length !== 2) process.exit(1);
if (calls.indexOf('/api/me') === -1) process.exit(2);
if (calls.indexOf('/api/plan') === -1) process.exit(3);
if (!started.me || !started.plan) process.exit(4);
if (typeof started.me.then !== 'function') process.exit(5);
process.exit(0);
""",
        encoding="utf-8",
    )
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True)

    assert result.returncode == 0, result.stdout + result.stderr


def test_the_prefetched_plan_is_used_instead_of_a_second_round_trip():
    html = read(APP)
    match = re.search(r"async function nacitajPlan\(gen\) \{.*?\n\}", html, re.S)
    assert match
    load_plan = match.group(0)

    assert "PlanPrefetch" in load_plan or "PLAN_PREFETCH" in load_plan, (
        "načítanie plánu musí siahnuť po už bežiacej požiadavke"
    )
    take = re.search(r"function takePlanPrefetch\(\) \{.*?\n\}", html, re.S)
    assert take, "predbežnú požiadavku možno použiť len raz — Response sa nedá čítať dvakrát"
    assert "= null" in take.group(0)


def test_every_plan_generation_path_uses_one_shared_in_flight_guard():
    html = read(APP)
    assert "let PLAN_REQUEST_IN_FLIGHT = {}" in html
    assert "function onePlanRequest(request)" in html
    assert "function requestPlan(kind, url)" in html

    for name in ("generujPlan", "preskladajPlan", "planZoSpajze"):
        fn = re.search(rf"function {name}\(\) \{{.*?\n\}}", html, re.S)
        assert fn, f"chýba {name}()"
        assert "requestPlan" in fn.group(0), f"{name} obchádza spoločný guard"


def test_a_202_acknowledgement_is_reused_after_the_first_request_finishes():
    html = read(APP)
    request = re.search(r"function requestPlan\(kind, url\) \{.*?\n\}", html, re.S)
    assert request, "generovanie potrebuje stavový guard aj po HTTP 202"
    assert "PLAN_PREPARATION" in request.group(0)
    assert "Promise.resolve" in request.group(0)
    assert "method:'POST'" in request.group(0)


@needs_node
def test_pending_acknowledgement_blocks_a_second_post_and_discards_stale_response(tmp_path):
    html = read(APP)
    one = re.search(r"function onePlanRequest\(request\) \{.*?\n\}", html, re.S)
    request = re.search(r"function requestPlan\(kind, url\) \{.*?\n\}", html, re.S)
    assert one and request
    script = tmp_path / "pending-plan-guard.js"
    script.write_text(
        "var PLAN_REQUEST_IN_FLIGHT={}, PLAN_PREPARATION=null, PLAN_CONTEXT_VERSION=0;\n"
        "var calls=0, resolveApi;\n"
        "function api(url, options) { calls++; return new Promise(function(resolve){resolveApi=resolve;}); }\n"
        "function setPlanPreparation(response, kind, version) { PLAN_PREPARATION={response:response,jobId:response.job_id,kind:kind,version:version}; return true; }\n"
        + one.group(0) + "\n" + request.group(0) + "\n"
        + "(async function(){\n"
        + "  var first=requestPlan('regular','/api/plan/generuj',{method:'POST'});\n"
        + "  resolveApi({status:'preparing',job_id:7,message:'Plán pripravujeme. Pokojne pokračuj inde.'});\n"
        + "  await first;\n"
        + "  await requestPlan('regular','/api/plan/generuj',{method:'POST'});\n"
        + "  if (calls !== 1) process.exit(1);\n"
        + "  PLAN_PREPARATION=null; PLAN_CONTEXT_VERSION=1;\n"
        + "  var stale=await requestPlan('regular','/api/plan/generuj',{method:'POST'});\n"
        + "  PLAN_CONTEXT_VERSION=2;\n"
        + "  resolveApi({status:'preparing',job_id:8,message:'Plán pripravujeme. Pokojne pokračuj inde.'});\n"
        + "  stale=await stale;\n"
        + "  if (!stale.stale || stale.plan_version !== 1) process.exit(2);\n"
        + "  if (PLAN_PREPARATION !== null) process.exit(3);\n"
        + "  process.exit(0);\n"
        + "})().catch(function(error){console.error(error);process.exit(99);});\n",
        encoding="utf-8",
    )
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@needs_node
def test_service_worker_auth_pages_never_fall_back_to_the_offline_app_shell(tmp_path):
    """Action-token pages must fail closed offline instead of rendering cached /app."""
    script = tmp_path / "sw-auth-network-first.js"
    script.write_text(
        SW_HARNESS
        + "\n(async () => {\n"
        + worker_source()
        + r"""
  await dispatch('install');
  store.set('https://uvar.si/app', Res('offline-shell'));
  const authPages = [
    '/prihlasenie', '/potvrdenie', '/heslo',
    '/api/auth/pages/potvrdenie', '/api/auth/pages/heslo'
  ];
  for (const path of ['/app', ...authPages]) {
    networkUp = true;
    const online = await dispatch('fetch', {request: request(path)});
    if (!online || online.body !== 'net:https://uvar.si' + path) process.exit(20);
  }
  networkUp = false;
  const appOffline = await dispatch('fetch', {request: request('/app')});
  if (!appOffline || appOffline.body !== 'offline-shell') process.exit(21);
  for (const path of authPages) {
    let failedClosed = false;
    try { await dispatch('fetch', {request: request(path)}); }
    catch (error) { failedClosed = error && error.message === 'offline'; }
    if (!failedClosed) process.exit(22);
  }
  process.exit(0);
})().catch(error => { console.error(error); process.exit(99); });
""",
        encoding="utf-8",
    )

    result = subprocess.run(
        [NODE, str(script)], capture_output=True, text=True, encoding="utf-8"
    )

    assert result.returncode == 0, result.stdout + result.stderr


@needs_node
def test_plan_generation_requests_share_one_in_flight_promise(tmp_path):
    """Štart a rýchle dvojkliknutie nesmú spustiť dva platené modelové behy."""
    html = read(APP)
    guard = re.search(r"function onePlanRequest\(request\) \{.*?\n\}", html, re.S)
    assert guard, "všetky generatívne cesty potrebujú jeden spoločný in-flight guard"

    script = tmp_path / "one-plan-request.js"
    script.write_text(
        "var PLAN_REQUEST_IN_FLIGHT = {};\n"
        + guard.group(0)
        + """
var calls = 0, finish;
function request() {
  calls++;
  return new Promise(function(resolve) { finish = resolve; });
}
(async function() {
  var first = onePlanRequest(request);
  var second = onePlanRequest(request);
  if (calls !== 1 || first !== second) process.exit(1);
  finish('ok');
  if (await first !== 'ok') process.exit(2);
  await new Promise(function(resolve) { setTimeout(resolve, 0); });
  var third = onePlanRequest(request);
  if (calls !== 2 || third === first) process.exit(3);
  finish('again');
  await third;
  process.exit(0);
})().catch(function(error) { console.error(error); process.exit(99); });
""",
        encoding="utf-8",
    )
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True)

    assert result.returncode == 0, result.stdout + result.stderr


@needs_node
def test_plan_guard_deduplicates_only_the_same_semantic_operation(tmp_path):
    html = read(APP)
    one = re.search(r"function onePlanRequest\(request\) \{.*?\n\}", html, re.S)
    request = re.search(r"function requestPlan\(kind, url\) \{.*?\n\}", html, re.S)
    assert one and request

    script = tmp_path / "semantic-plan-guard.js"
    script.write_text(
        "var PLAN_REQUEST_IN_FLIGHT={}, PLAN_PREPARATION=null, PLAN_CONTEXT_VERSION=0;\n"
        "var calls=[], resolvers={};\n"
        "function api(url) { calls.push(url); return new Promise(function(resolve){resolvers[url]=resolve;}); }\n"
        "function setPlanPreparation() {}\n"
        + one.group(0) + "\n" + request.group(0) + "\n"
        + "(async function(){\n"
        + "  var regular=requestPlan('regular','/api/plan/generuj',{method:'POST'});\n"
        + "  var duplicate=requestPlan('regular','/api/plan/generuj',{method:'POST'});\n"
        + "  var pantry=requestPlan('pantry','/api/plan/zo-spajze',{method:'POST'});\n"
        + "  if (regular !== duplicate || pantry === regular) process.exit(1);\n"
        + "  if (calls.length !== 2 || calls[0] === calls[1]) process.exit(2);\n"
        + "  resolvers['/api/plan/generuj']({jedla:[{nazov:'Bezny'}]});\n"
        + "  resolvers['/api/plan/zo-spajze']({jedla:[{nazov:'Spajza'}]});\n"
        + "  var values=await Promise.all([regular,duplicate,pantry]);\n"
        + "  if (values[0] !== values[1] || values[0] === values[2]) process.exit(3);\n"
        + "})().catch(function(error){console.error(error);process.exit(99);});\n",
        encoding="utf-8",
    )
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True)

    assert result.returncode == 0, result.stdout + result.stderr


@needs_node
def test_a_known_returning_user_sees_the_shell_before_the_network_answers(tmp_path):
    """Meno v hlavičke a spodné menu vieme nakresliť z pamäte, bez čakania."""
    html = read(APP)
    key = re.search(r"const PROFILE_KEY = '[^']+';", html)
    assert key, "kľúč v localStorage musí byť pomenovaný na jednom mieste"
    pieces = [key.group(0)]
    for signature in (r"function cachedProfile\(\) \{",
                      r"function rememberProfile\(me\) \{",
                      r"function paintKnownShell\(\) \{"):
        match = re.search(signature + r".*?\n\}", html, re.S)
        assert match, "chýba " + signature
        pieces.append(match.group(0))

    script = tmp_path / "instant-shell.js"
    script.write_text(
        """
var store = {};
var localStorage = {
  getItem: function (k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
  setItem: function (k, v) { store[k] = String(v); },
  removeItem: function (k) { delete store[k]; }
};
var header = {textContent: ''};
var navVisible = false;
var navigationReady = null;
function $(s) { if (s === '#hdr') return header; throw new Error(s); }
function showNav() { navVisible = true; }
function setNavigationReady(ready) { navigationReady = !!ready; }
"""
        + "\n".join(pieces)
        + """
if (paintKnownShell() !== false) process.exit(1);      // neznámy človek: nič nekreslíme
rememberProfile({email: 'jano@uvar.si', osoby: 4, frekvencia: 2,
                 obchody: ['Lidl'], onboarding: true, spajza: ['ryza']});
if (paintKnownShell() !== true) process.exit(2);
    if (header.textContent !== 'Tvoj plán') process.exit(3);
if (!navVisible) process.exit(4);
if (navigationReady !== false) process.exit(7);
var saved = JSON.stringify(store);
// Ceny sa neukladajú NIKDY — inak by sme raz ukázali neplatnú akciu.
if (saved.indexOf('cena') !== -1 || saved.indexOf('nakupny_zoznam') !== -1) process.exit(5);
    if (saved.indexOf('spajza') !== -1) process.exit(6);
    if (saved.indexOf('jano@uvar.si') !== -1 || saved.indexOf('email') !== -1) process.exit(8);
process.exit(0);
""",
        encoding="utf-8",
    )
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True)

    assert result.returncode == 0, result.stdout + result.stderr


@needs_node
def test_retrying_after_an_outage_issues_brand_new_requests(tmp_path):
    """Zamietnutý sľub ostane zamietnutý — „Skúsiť znova" musí začať odznova."""
    html = read(APP)
    pieces = []
    for signature in (r"async function fetchWithTimeout\(url, options\) \{",
                      r"function startupRequests\(request\) \{",
                      r"function beginStartup\(\) \{"):
        match = re.search(signature + r".*?\n\}", html, re.S)
        assert match, "chýba " + signature
        pieces.append(match.group(0))

    offline = re.search(r"function viewOffline\(message\) \{.*?\n\}", html, re.S)
    assert offline
    assert "beginStartup()" in offline.group(0), (
        "tlačidlo Skúsiť znova by inak navždy čakalo na už zlyhanú požiadavku"
    )

    script = tmp_path / "startup-retry.js"
    script.write_text(
        "var STARTUP = null, PLAN_PREFETCH = null, REQUEST_TIMEOUT_MS=12000;\nvar attempts = 0;\n"
        "function fetch(url) { attempts++; return Promise.reject(new Error('offline')); }\n"
        + "\n".join(pieces)
        + """
var first = beginStartup();
if (attempts !== 2) process.exit(1);
var second = beginStartup();
if (attempts !== 4) process.exit(2);          // nové požiadavky, nie tie staré
if (first.me === second.me) process.exit(3);
if (PLAN_PREFETCH !== second.plan) process.exit(4);
process.exit(0);
""",
        encoding="utf-8",
    )
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True)

    assert result.returncode == 0, result.stdout + result.stderr


def test_the_remembered_profile_is_forgotten_when_the_session_ends():
    html = read(APP)
    login = re.search(r"function viewLogin\(sent, previousEmail\) \{.*?\n\}", html, re.S)
    assert login
    assert "forgetProfile()" in login.group(0), (
        "po odhlásení nesmie v hlavičke ostať cudzie meno"
    )


# ------------------------------------------------------------------ payload
@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_no_page_blocks_first_paint_on_an_external_subresource(page):
    """V <head> nesmie byť nič, čo drží prvé vykreslenie a beží po cudzej sieti."""
    head = head_of(read(page))
    for tag in re.findall(r"<(?:link|script)\b[^>]*>", head):
        blocking = "<script" in tag or "stylesheet" in tag or "preload" in tag
        remote = re.search(r"(?:href|src)=[\"'](?:https?:)?//", tag)
        assert not (blocking and remote), "render-blocking cudzí zdroj v <head>: " + tag
    assert "preconnect" not in head, (
        "preconnect na cudziu doménu je len obväz na chybu, ktorú riešime self-hostingom"
    )


def test_the_landing_ships_no_second_copy_of_the_receipt():
    """Bloček kreslí JavaScript z aktuálnych dát; zamrznutá kópia v HTML je mŕtvy balast."""
    html = read(LANDING)
    receipt = re.search(r"<!-- RCPT:START -->(.*?)<!-- RCPT:END -->", html, re.S)
    assert receipt, "značky musia ostať, tvoj nástroj recepty.py ich hľadá"

    frozen = receipt.group(1)
    assert "rcpt-logo" not in frozen, "statická kópia bločku sa nikdy nezobrazí"
    assert "2,89" not in frozen, "zamrznuté ceny z minulého týždňa nesmú ísť do sveta"
    assert 'id="landing-data" aria-live="polite" hidden' in html


# Vedomé navýšenia stropu appky od 37 600 B (B pri gzip level 5).
APP_GZIP_CAP_NOTES = {
    "denný strop až po žiadosti o iný plán, podaný ako výhoda Premium": 200,
    "onboarding: režimy pre práve zvolené obchody, rovno do plánu": 550,
    "registrácia: deep link, chyba pri poli, poslať znova, zlá adresa": 570,
    "profil: predplatné a nastavenia navrchu, zabezpečenie zbalené": 110,
    "prístupnosť: frekvencia ako rádiová skupina so šípkami, kontrast": 250,
    "kontakt na podporu z jednej konštanty SUPPORT_EMAIL": 120,
    "fotka receptu v jedálničku: náhľad v riadku a fotka pri recepte": 400,
    "finálne testovanie: kontrola e-mailu, slovenská chyba pri neúplnej odpovedi": 200,
}


def test_app_render_critical_first_load_keeps_a_tight_gzip_budget():
    """Strop, aby stránky ticho nenarástli späť.

    Caddy posiela gzip, takže rozhoduje komprimovaná veľkosť, nie tá na disku.
    Merané 21. 8. 2026: app.html 13 064 B, index.html 11 161 B — stropy majú
    zopár percent rezervy na bežné úpravy textov, nie na ďalšiu vrstvu kódu.

    21. 8. 2026 pribudla zamknutá špajza s ukážkou (celá obrazovka navyše) a
    denný strop prepočtov: app.html 14 909 B. Strop appky sa raz zdvihol na
    15 400 B — vedome a s číslom, nie potichu. Ďalší rast musí opäť obhájiť
    vlastná obrazovka, nie pár riadkov navyše.

    24. 8. 2026: modelový príklad prestal byť zamrznutou fikciou v HTML a kreslí
    ho renderModel() z overených letákových dát. Odišlo 66 riadkov opakujúceho
    sa markupu (gzip ich stláčal takmer na nič), prišiel generátor — index.html
    11 161 → 12 183 B. Za tých ~1 kB sa kupuje to, že sekcia buď ukáže doložené
    čísla aktuálneho týždňa, alebo sa nevykreslí vôbec. Strop 12 400 B.

    24. 8. 2026: špajza sa oddelila od skladania plánu. Nákupný zoznam dostal
    celý nový režim — položky „máš doma", zhrnutie „zaplatíš X namiesto Y" a
    zrušenie zle spárovanej zhody, ktoré si pamätá localStorage; k tomu pribudla
    vyhradená cesta „navrhni jedlá z toho, čo mám doma" a recept konečne ukazuje
    dávky, porcie a pre koho sa varí. app.html 14 909 → 17 165 B. Strop appky sa
    druhýkrát dvíha vedome a s číslom: 17 400 B. Toto je posledný raz, čo sa
    zmestí do jedného kroku — ďalší rast už chce revíziu, nie zdvihnutie stropu.

    25. 8. 2026: profil domácnosti rozlíšil dospelých a deti, pridal prístupné
    počítadlá, validáciu, vysvetlenie detskej porcie a zloženie domácnosti aj
    počet dní pri recepte. app.html 17 310 → 18 273 B. Zdokumentovaný strop je
    18 500 B; pôvodné vysvetľujúce komentáre zostali zachované.

    28. 8. 2026: plán sa po HTTP 202 pripravuje na pozadí, navigácia zostáva
    aktívna a klient kontroluje iba GET stav. Strop sa zdvíha na 19 100 B.

    29. 8. 2026: aplikácia dostala kompletný responzívny vizuálny systém,
    prístupnú SVG navigáciu a skeleton plánu. Gzip narástol na 19 595 B;
    vedomý strop 19 800 B stále drží celý shell pod 20 kB.

    30. 8. 2026: pribudla celá vrstva účtov — heslo, obnova, voliteľný Passkey,
    zoznam zariadení, bezpečné migračné stavy a ich prístupné mobilné UI.
    Render-critical rozpočet ráta HTML aj každý lokálny blokujúci stylesheet.
    Po spätnom inline kritických štýlov a cielenej minifikácii CSS/HTML whitespace
    má jediný offline shell 26 544 B pri gzip level 5. Praktický strop 26 700 B
    ponecháva aspoň 300 B pod pevným 27 000 B limitom. Landing ostáva nezmenený.

    31. 8. 2026: jeden offline shell pribudol o štyri používateľské funkcie bez
    ďalšej siete: 2×2 stravovacie režimy, množstevná špajza s jediným zápisom,
    vedomé uloženie zvyšku nákupu a výživová/alergénová páska pri recepte.
    Nameraných 30 134 B ostáva približne 30 kB gzip; strop 30 500 B necháva
    300 B rezervu a nemení počet požiadaviek ani blokujúcich aktív.

    Následná kontrola schémy pridala podporu deterministických aj starších
    súčtov, fail-closed režimy stravovania, prístupné editory a bezpečné ručné
    uloženie zvyšku. Po doplnení približných kcal na dospelú porciu má shell
        približne 31 157 B. Transparentný strop 31 450 B ponecháva 293 B rezervy
        bez ďalšej požiadavky a bez plošnej minifikácie JavaScriptu.

        3. 9. 2026: Free plán dostal pravdivý výber jedného obchodu a Premium
        viacobchodový výber vrátane prístupných tlačidiel a obnovy po zmene nároku.
        Kontrolovaný shell má 31 532 B; strop 31 800 B ponecháva rezervu bez novej
        požiadavky alebo blokujúceho aktíva.

        6. 9. 2026: deterministické recepty oddeľujú letákové suroviny od bežného
        dokúpenia. Rozhranie preto pri neznámej cene nič nevymýšľa, vysvetľuje
        rozsah súčtu aj vplyv špajze. Shell má 31 974 B pri gzip level 5. Strop
        32 300 B zachováva približne 300 B rezervu a stále ostáva okolo 32 kB.

        Následná release kontrola zapojila rovnaký 12-sekundový timeout aj do účtov
            a oddelila súbežné bežné, nútené a špajzové požiadavky. Shell má 32 742 B;
            pevný strop 33 000 B ponecháva 258 B rezervu a nemení počet požiadaviek.

            Vernostné ceny pribudli ako podmienená alternatíva pri surovine aj v
            nákupnom zozname; hlavné súčty ostávajú cenou pre každého. Shell má
            33 257 B a strop 33 600 B ponecháva vyše 300 B rezervy bez novej siete.

            7. 9. 2026: platobne pripravený profil doplnil odstúpenie, reklamáciu,
            export a bezpečné zmazanie účtu spolu s auditovaným súhlasom pri kúpe.
            Review potvrdil, že rozdelenie by pridalo ďalšiu sieťovú závislosť do
            profilovej obrazovky; jeden offline shell má 37 180 B. Strop 37 600 B
            necháva 420 B rezervu a stále drží prvé načítanie pod 38 kB gzip.

            13. 9. 2026: správa ročného predplatného sa načíta až pri otvorení
            Profilu. Úvodný offline shell preto nesmie prekročiť pôvodný pevný
            strop 37 600 B; profilový modul má vlastný samostatný strop.

            20. 10. 2026 (UX revízia pred spustením platieb): shell mal presne
            37 600 B, teda nulovú rezervu. Každá oprava z revízie dvíha strop
            vedome a s číslom v APP_GZIP_CAP_NOTES; súčet ostáva pod 40 kB.
    """
    assets = [("/app", APP), *local_render_blocking_stylesheets(APP)]
    measured = [
        (url, len(gzip.compress(path.read_bytes(), 5))) for url, path in assets
    ]
    compressed = sum(size for _url, size in measured)
    cap = 37_600 + sum(APP_GZIP_CAP_NOTES.values())
    assert cap <= 40_000
    assert compressed <= cap, (
        f"render-critical prvé načítanie má {compressed} B pri gzip level 5; "
        f"požadovaný strop je {cap} B; aktíva: {measured}"
    )


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.name)
def test_every_local_render_blocking_stylesheet_is_shipped(page):
    for url, path in local_render_blocking_stylesheets(page):
        assert path.is_file(), f"{page} odkazuje na chýbajúci render-critical {url}"


LANDING_GZIP_CAP = 15_300


def test_landing_stays_within_its_transfer_budget_at_deployed_gzip_level():
    """Pevný strop landingu.

    20. 10. 2026: globálne `[hidden]{display:none!important}` (17 B gzip)
    opravilo stavový riadok, ktorý `display:flex` ukazoval aj pri aktuálnych
    cenách. Landing mal predtým presne 12 100 B, teda nulovú rezervu, a tak
    sa strop vedome a s číslom dvíha o 50 B na 12 450 B. Deep link
    /app?registracia pre nové návštevy pridal ďalších 9 B: strop 12 500 B.

    29. 10. 2026: redizajn landingu (svetlý dizajn z Claude Design). Pribudli
    tri inline SVG ilustrácie surovín v hero (~1 kB gzip), SVG sprite ikoniek
    krokov a výhod, realistický bloček (perforácia, čiarový kód, tlač zo
    slotu) a skeleton stavu „ceny obnovujeme" — všetko bez obrázkov a bez
    novej požiadavky; Anton sa z landingu úplne vypustil. Landing má 14 110 B.
    Strop sa vedome dvíha na 14 500 B; praktická rezerva 300 B platí ďalej.

    10. 12. 2026: viac výziev na registráciu. Medzi hero a cenníkom bolo na
    mobile ~6 000 px bez tlačidla; pribudli výzvy po krokoch a po ukážke
    týždňa, záverečná sekcia po otázkach a spodná lišta na mobile (CSS +
    ~0,5 kB JS bez novej požiadavky). Landing má ~14 600 B, strop sa vedome
    dvíha na 15 000 B.

    11. 12. 2026: finálne testovanie (alfa tester) — bloček ukazuje počet
    balení a hmotnosť váženej položky, formulár overuje odpoveď MailerLite.
    Landing má ~14 830 B, strop 15 300 B.
    """
    compressed = len(gzip.compress(LANDING.read_bytes(), 5))
    assert compressed <= LANDING_GZIP_CAP, (
        f"{LANDING} sa pri gzip level 5 prenáša ako {compressed} B; "
        f"strop je {LANDING_GZIP_CAP} B"
    )


def test_landing_keeps_practical_headroom_with_deployed_gzip_level():
    """Caddy level 5 musí nechať aspoň 300 B pod pevným stropom."""
    compressed = len(gzip.compress(LANDING.read_bytes(), 5))

    assert compressed <= LANDING_GZIP_CAP - 300, (
        f"{LANDING} sa pri gzip level 5 prenáša ako {compressed} B; "
        f"praktický strop s rezervou je {LANDING_GZIP_CAP - 300} B"
    )
