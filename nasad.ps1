# Uvar.si - nasadenie jednym prikazom.
# Pouzitie:  cd "$env:USERPROFILE\OneDrive\Online produkt"; .\nasad.ps1
# Nahra subory na jarvis, restartuje sluzby a overi, ze vsetko bezi.
# Zdielany Caddyfile sa nemeni. V planovaci uloh sa atomicky meni iba presne
# ohraniceny Uvar.si rozvrh; zaznamy Taktik-mapa a inych sluzieb sa zachovaju.
#
# PRAVIDLO: nasadenie MUSI vediet zlyhat. Kazde vzdialene volanie kontroluje
# navratovy kod a pri prvej chybe sa konci `exit 1`. Na serveri bezi aj druha
# appka (taktik-mapa, Caddy site mapa.89.167.72.159.sslip.io) - jej site blok
# sa kontroluje pred aj po uprave Caddyfile a nic sa nezapise, kym config
# neprejde validaciou.

$ErrorActionPreference = "Stop"
$B = $PSScriptRoot
$script:LiveMutationStarted = $false
$script:RollbackAttempted = $false
function Krok($t) { Write-Host "`n=== $t" -ForegroundColor Cyan }
function Ok($t)   { Write-Host "  OK  $t" -ForegroundColor Green }
function Zle($t)  { Write-Host "  !!  $t" -ForegroundColor Red }
function Zlyhaj($t) {
  Zle $t
  if ($script:LiveMutationStarted -and -not $script:RollbackAttempted) {
    $script:RollbackAttempted = $true
    VratPredosleUvarsi
  }
  Write-Host "`nNASADENIE ZLYHALO - na serveri sa nic dalsie nemenilo." -ForegroundColor Red
  exit 1
}
function Vyzaduj($popis) {
  if ($LASTEXITCODE -ne 0) { Zlyhaj "$popis (navratovy kod $LASTEXITCODE)" }
}
function VratPredosleUvarsi {
  Krok "Rollback Uvar.si appky a worker jednotky"
  $rollback = @'
set -u
. /opt/uvarsi/releases/manual-stage/hetzner/uvarsi-deploy-state.sh || exit 1
OK=1
uvarsi_restore /opt/uvarsi/releases/manual-predosle || OK=0
uvarsi_restore_supervisor_schedule /opt/uvarsi/releases/manual-predosle || OK=0
exit $((1 - OK))
'@ -replace "`r`n", "`n"
  $rollback | ssh jarvis "tr -d '\r' > /tmp/uvarsi_rollback.sh; bash /tmp/uvarsi_rollback.sh"
  if ($LASTEXITCODE -ne 0) {
    Zle "rollback predoslej Uvar.si appky alebo worker jednotky zlyhal"
  } else {
    Ok "predosla Uvar.si appka a worker jednotka obnovene"
  }
}
trap {
  Zle "neočakávaná chyba: $($_.Exception.Message)"
  if ($script:LiveMutationStarted -and -not $script:RollbackAttempted) {
    $script:RollbackAttempted = $true
    VratPredosleUvarsi
  }
  exit 1
}

Krok "1/8  Priecinky na serveri a upload staging"
ssh jarvis "set -eu; rm -rf /opt/uvarsi/releases/manual-stage; mkdir -p /opt/uvarsi/releases/manual-stage/app/static /opt/uvarsi/releases/manual-stage/hetzner /opt/uvarsi/releases/manual-stage/cloudflare/tesco-bridge/src /var/www/uvarsi /var/lib/uvarsi"
Vyzaduj "priecinky na serveri sa nepodarilo vytvorit"
Ok "pripravene"

Krok "2/8  Kontrola uvarsi.env (hodnoty klucov sa NIKDY nevypisuju ani nenahravaju)"
$envCheck = @'
set -u
F=/opt/uvarsi/uvarsi.env
if [ ! -f "$F" ]; then
  echo "CHYBA: subor uvarsi.env na serveri neexistuje"
  exit 1
fi
CHYBA=0
for k in ANTHROPIC_API_KEY RESEND_API_KEY UVARSI_ENV UVARSI_TESCO_BRIDGE_URL UVARSI_TESCO_BRIDGE_WORKER_HOST UVARSI_TESCO_BRIDGE_RELEASE UVARSI_TESCO_BRIDGE_VERSION_ID UVARSI_TESCO_BRIDGE_SECRET; do
  if grep -Eq "^[[:space:]]*(export[[:space:]]+)?${k}=[^[:space:]]" "$F"; then
    echo "  $k: pritomny"
  else
    echo "  $k: CHYBA"
    CHYBA=1
  fi
done
exit $CHYBA
'@ -replace "`r`n", "`n"
$envCheck | ssh jarvis "tr -d '\r' > /tmp/uvarsi_env_check.sh; bash /tmp/uvarsi_env_check.sh"
Vyzaduj "uvarsi.env na serveri chyba alebo v nom nie su vsetky povinne kluce"
Ok "env ma vsetky povinne kluce (hodnoty neboli vypisane)"

Krok "3/8  Nahravam subory"
$svc = @'
[Unit]
Description=Uvarsi app
After=network.target

[Service]
WorkingDirectory=/opt/uvarsi/app
Environment=UVARSI_URL=https://uvar.si
Environment=UVARSI_LANDING_DATA=/var/lib/uvarsi/landing_data.json
Environment=UVARSI_VERSION_FILE=/opt/uvarsi/VERSION
EnvironmentFile=-/opt/uvarsi/uvarsi-recipe-engine.env
ExecStart=/opt/uvarsi/venv/bin/python -m uvicorn server:app --host 127.0.0.1 --port 8090
Restart=always

[Install]
WantedBy=multi-user.target
'@ -replace "`r`n", "`n"
$backup = @'
set -eu
. /opt/uvarsi/releases/manual-stage/hetzner/uvarsi-deploy-state.sh
uvarsi_snapshot /opt/uvarsi/releases/manual-predosle
uvarsi_snapshot_supervisor_schedule /opt/uvarsi/releases/manual-predosle
'@ -replace "`r`n", "`n"

$subory = @(
  @{ l = "$B\app\config.py";            r = "/opt/uvarsi/app/config.py" },
  @{ l = "$B\app\db_rezim.py";          r = "/opt/uvarsi/app/db_rezim.py" },
  @{ l = "$B\app\naklady.py";           r = "/opt/uvarsi/app/naklady.py" },
  @{ l = "$B\app\auth_data.py";         r = "/opt/uvarsi/app/auth_data.py" },
  @{ l = "$B\app\account_data.py";      r = "/opt/uvarsi/app/account_data.py" },
  @{ l = "$B\app\customer_requests.py"; r = "/opt/uvarsi/app/customer_requests.py" },
  @{ l = "$B\app\customer_requests_cli.py"; r = "/opt/uvarsi/app/customer_requests_cli.py" },
  @{ l = "$B\app\operator_profile.py";  r = "/opt/uvarsi/app/operator_profile.py" },
  @{ l = "$B\app\legal_pages.py";       r = "/opt/uvarsi/app/legal_pages.py" },
  @{ l = "$B\app\payment_readiness.py"; r = "/opt/uvarsi/app/payment_readiness.py" },
  @{ l = "$B\app\payment_smoke_marker.py"; r = "/opt/uvarsi/app/payment_smoke_marker.py" },
  @{ l = "$B\app\subscription_lifecycle_probe.py"; r = "/opt/uvarsi/app/subscription_lifecycle_probe.py" },
  @{ l = "$B\app\source_policy.py";     r = "/opt/uvarsi/app/source_policy.py" },
  @{ l = "$B\app\weekly_data.py";       r = "/opt/uvarsi/app/weekly_data.py" },
  @{ l = "$B\app\offer_data.py";        r = "/opt/uvarsi/app/offer_data.py" },
  @{ l = "$B\app\landing_data.py";      r = "/opt/uvarsi/app/landing_data.py" },
  @{ l = "$B\app\landing_static.py";    r = "/opt/uvarsi/app/landing_static.py" },
  @{ l = "$B\app\library_gate.py";      r = "/opt/uvarsi/app/library_gate.py" },
  @{ l = "$B\app\ingredient_catalog.py"; r = "/opt/uvarsi/app/ingredient_catalog.py" },
  @{ l = "$B\app\nutrition.py";         r = "/opt/uvarsi/app/nutrition.py" },
  @{ l = "$B\app\offer_matcher.py";     r = "/opt/uvarsi/app/offer_matcher.py" },
  @{ l = "$B\app\quantity_math.py";     r = "/opt/uvarsi/app/quantity_math.py" },
  @{ l = "$B\app\recipe_catalog.py";    r = "/opt/uvarsi/app/recipe_catalog.py" },
  @{ l = "$B\app\recipe_matcher.py";    r = "/opt/uvarsi/app/recipe_matcher.py" },
  @{ l = "$B\app\recipe_provenance.py"; r = "/opt/uvarsi/app/recipe_provenance.py" },
  @{ l = "$B\app\recipe_workflow.py";   r = "/opt/uvarsi/app/recipe_workflow.py" },
  @{ l = "$B\app\regular_purchase.py";  r = "/opt/uvarsi/app/regular_purchase.py" },
  @{ l = "$B\app\recipe_renderer.py";   r = "/opt/uvarsi/app/recipe_renderer.py" },
  @{ l = "$B\app\public_pages.py";      r = "/opt/uvarsi/app/public_pages.py" },
  @{ l = "$B\app\receipt_data.py";      r = "/opt/uvarsi/app/receipt_data.py" },
  @{ l = "$B\app\plan_data.py";         r = "/opt/uvarsi/app/plan_data.py" },
  @{ l = "$B\app\plan_jobs.py";         r = "/opt/uvarsi/app/plan_jobs.py" },
  @{ l = "$B\app\plan_calendar.py";     r = "/opt/uvarsi/app/plan_calendar.py" },
  @{ l = "$B\app\plan_shortlist.py";    r = "/opt/uvarsi/app/plan_shortlist.py" },
  @{ l = "$B\app\plan_worker.py";       r = "/opt/uvarsi/app/plan_worker.py" },
  @{ l = "$B\app\deterministic_plan.py"; r = "/opt/uvarsi/app/deterministic_plan.py" },
  @{ l = "$B\app\predpocet.py";         r = "/opt/uvarsi/app/predpocet.py" },
  @{ l = "$B\app\predplatne.py";        r = "/opt/uvarsi/app/predplatne.py" },
  @{ l = "$B\app\server.py";            r = "/opt/uvarsi/app/server.py" },
  @{ l = "$B\app\platby.py";            r = "/opt/uvarsi/app/platby.py" },
  @{ l = "$B\app\premium_cli.py";       r = "/opt/uvarsi/app/premium_cli.py" },
  @{ l = "$B\app\rekonciliacia.py";     r = "/opt/uvarsi/app/rekonciliacia.py" },
  @{ l = "$B\app\zbierac_akcii.py";     r = "/opt/uvarsi/app/zbierac_akcii.py" },
  @{ l = "$B\app\zmena_dna.py";         r = "/opt/uvarsi/app/zmena_dna.py" },
  @{ l = "$B\app\zdrojove_podklady.py";  r = "/opt/uvarsi/app/zdrojove_podklady.py" },
  @{ l = "$B\hetzner\refresh_blocek.py"; r = "/opt/uvarsi/refresh_blocek.py" },
  @{ l = "$B\hetzner\recepty.py";       r = "/opt/uvarsi/recepty.py" },
  @{ l = "$B\hetzner\dozorca.sh";       r = "/opt/uvarsi/dozorca.sh" },
  @{ l = "$B\hetzner\zaloha.sh";        r = "/opt/uvarsi/zaloha.sh" },
  @{ l = "$B\hetzner\payment-smoke.py"; r = "/opt/uvarsi/payment-smoke.py" },
  @{ l = "$B\hetzner\payment-lifecycle-probe.py"; r = "/opt/uvarsi/payment-lifecycle-probe.py" },
  @{ l = "$B\hetzner\uvarsi-deploy-state.sh"; r = "/opt/uvarsi/uvarsi-deploy-state.sh" },
  @{ l = "$B\hetzner\uvarsi_cloudflare_worker.py"; r = "/opt/uvarsi/uvarsi_cloudflare_worker.py" },
  @{ l = "$B\hetzner\uvarsi_tesco_bridge_repair.py"; r = "/opt/uvarsi/uvarsi_tesco_bridge_repair.py" },
  @{ l = "$B\cloudflare\tesco-bridge\src\worker.js"; r = "/opt/uvarsi/tesco-bridge-worker.js" },
  @{ l = "$B\hetzner\recipe-engine-rollout.sh"; r = "/opt/uvarsi/recipe-engine-rollout.sh" },
  @{ l = "$B\hetzner\recipe-engine.target"; r = "/opt/uvarsi/recipe-engine.target" },
  @{ l = "$B\hetzner\uvarsi-plan-worker.service"; r = "/etc/systemd/system/uvarsi-plan-worker.service" },
  @{ l = "$B\requirements-auth.txt";       r = "/opt/uvarsi/requirements-auth.txt" },
  @{ l = "$B\VERSION";                  r = "/opt/uvarsi/VERSION" },
  @{ l = "$B\index.html";               r = "/var/www/uvarsi/index.html" },
  @{ l = "$B\sw.js";                    r = "/var/www/uvarsi/sw.js" }
)
foreach ($s in $subory) {
  if (-not (Test-Path $s.l)) { Zlyhaj "chyba lokalny subor $($s.l)" }
  $nazov = Split-Path $s.l -Leaf
  if ($s.r.StartsWith("/opt/uvarsi/app/")) { $ciel = "/opt/uvarsi/releases/manual-stage/app/$nazov" }
  elseif ($s.r -eq "/opt/uvarsi/requirements-auth.txt") { $ciel = "/opt/uvarsi/releases/manual-stage/requirements-auth.txt" }
  elseif ($s.r -eq "/opt/uvarsi/VERSION") { $ciel = "/opt/uvarsi/releases/manual-stage/VERSION" }
  elseif ($s.r -eq "/var/www/uvarsi/index.html") { $ciel = "/opt/uvarsi/releases/manual-stage/index.html" }
  elseif ($s.r -eq "/var/www/uvarsi/sw.js") { $ciel = "/opt/uvarsi/releases/manual-stage/sw.js" }
  elseif ($s.r -eq "/opt/uvarsi/tesco-bridge-worker.js") { $ciel = "/opt/uvarsi/releases/manual-stage/cloudflare/tesco-bridge/src/worker.js" }
  else { $ciel = "/opt/uvarsi/releases/manual-stage/hetzner/$nazov" }
  scp -q $s.l "jarvis:$ciel"
  Vyzaduj "prenos zlyhal: $($s.l)"
  Ok (Split-Path $s.l -Leaf)
}
if (-not (Test-Path "$B\app\static")) { Zlyhaj "chyba lokalny priecinok $B\app\static" }
scp -q -r "$B\app\static\*" "jarvis:/opt/uvarsi/releases/manual-stage/app/static/"
Vyzaduj "prenos zlyhal: app\static"
Ok "static/ (PWA)"

$ingredientCatalog = "$B\app\catalog\ingredients.json"
$recipeSourcesCatalog = "$B\app\catalog\recipe_sources.json"
$slovakFormsCatalog = "$B\app\catalog\slovak_ingredient_forms.json"
$recipeManifest = "$B\app\catalog\recipes\manifest.json"
foreach ($povinnyCatalogSubor in @($ingredientCatalog, $recipeSourcesCatalog, $slovakFormsCatalog, $recipeManifest)) {
  if (
    -not (Test-Path $povinnyCatalogSubor -PathType Leaf) -or
    (Get-Item $povinnyCatalogSubor).Length -le 0
  ) {
    Zlyhaj "chyba neprazdny lokalny subor $povinnyCatalogSubor"
  }
}
$recipeJson = @(
  Get-ChildItem "$B\app\catalog\recipes" -File -Filter "*.json" |
    Where-Object { $_.Name -ne "manifest.json" }
)
if ($recipeJson.Count -eq 0) {
  Zlyhaj "chyba lokalny receptovy JSON v $B\app\catalog\recipes"
}
foreach ($recept in $recipeJson) {
  if ($recept.Name -cnotmatch '^[a-z0-9_-]+\.json$') {
    Zlyhaj "nebezpecny nazov receptoveho JSON: $($recept.Name)"
  }
  if ($recept.Length -le 0) {
    Zlyhaj "receptovy JSON je prazdny: $($recept.FullName)"
  }
}
ssh jarvis "mkdir -p /opt/uvarsi/releases/manual-stage/app/catalog/recipes"
Vyzaduj "staging priecinka receptoveho katalogu zlyhal"
scp -q $ingredientCatalog "jarvis:/opt/uvarsi/releases/manual-stage/app/catalog/ingredients.json"
Vyzaduj "prenos zlyhal: app\catalog\ingredients.json"
scp -q $recipeSourcesCatalog "jarvis:/opt/uvarsi/releases/manual-stage/app/catalog/recipe_sources.json"
Vyzaduj "prenos zlyhal: app\catalog\recipe_sources.json"
scp -q $slovakFormsCatalog "jarvis:/opt/uvarsi/releases/manual-stage/app/catalog/slovak_ingredient_forms.json"
Vyzaduj "prenos zlyhal: app\catalog\slovak_ingredient_forms.json"
scp -q $recipeManifest "jarvis:/opt/uvarsi/releases/manual-stage/app/catalog/recipes/manifest.json"
Vyzaduj "prenos zlyhal: app\catalog\recipes\manifest.json"
foreach ($recept in $recipeJson) {
  scp -q $recept.FullName "jarvis:/opt/uvarsi/releases/manual-stage/app/catalog/recipes/$($recept.Name)"
  Vyzaduj "prenos zlyhal: app\catalog\recipes\$($recept.Name)"
}
Ok "receptovy katalog (iba runtime JSON subory)"

# Windows uklada .sh s CRLF; po binarnom scp je shebang "#!/bin/bash\r" a Linux
# hlada interpret /bin/bash\r -> "cannot execute: required file not found".
ssh jarvis "sed -i 's/\r//' /opt/uvarsi/releases/manual-stage/hetzner/*.sh; chmod +x /opt/uvarsi/releases/manual-stage/hetzner/*.sh"
Vyzaduj "normalizacia koncov riadkov v shell skriptoch zlyhala"
Ok "shell skripty maju LF konce riadkov"
$svc | ssh jarvis "tr -d '\r' > /opt/uvarsi/releases/manual-stage/hetzner/uvarsi.service"
Vyzaduj "staging systemd jednotky uvarsi zlyhal"

Krok "4/8  Python venv a zavislosti"
# Kandidatsky import a smoke bezia az po priprave vsetkych runtime zavislosti.
# Inak by bezpecnostna brana mohla odmietnut dobry release len preto, ze novy
# balicek sa instaloval az po prepnutí zivej appky.
ssh jarvis "set -eu; [ -x /opt/uvarsi/venv/bin/python ] || python3 -m venv /opt/uvarsi/venv; /opt/uvarsi/venv/bin/pip -q install fastapi uvicorn anthropic pillow requests -r /opt/uvarsi/releases/manual-stage/requirements-auth.txt; command -v sqlite3 >/dev/null || apt-get install -y sqlite3 util-linux >/dev/null 2>&1; command -v flock >/dev/null || apt-get install -y util-linux >/dev/null 2>&1; command -v sqlite3 >/dev/null; command -v flock >/dev/null"
Vyzaduj "venv alebo zavislosti sa nepodarilo pripravit"
Ok "venv, zavislosti, sqlite3 aj flock"

$releasePreflight = @'
set -eu
STAGE=/opt/uvarsi/releases/manual-stage
PY=/opt/uvarsi/venv/bin/python
[ -x "$PY" ]
cd "$STAGE"
UVARSI_RECIPE_ENGINE=off PLATBY_ZAPNUTE=0 UVARSI_PAYMENTS_ENABLED=0 \
  "$PY" -m app.library_gate >/dev/null
rm -f /tmp/uvarsi-manual-recipe-smoke.json
cd "$STAGE/app"
UVARSI_URL=https://uvar.si UVARSI_VERSION_FILE="$STAGE/VERSION" \
  UVARSI_RECIPE_ENGINE=on PLATBY_ZAPNUTE=0 UVARSI_PAYMENTS_ENABLED=0 \
  UVARSI_RECIPE_SMOKE_STATE=/tmp/uvarsi-manual-recipe-smoke.json \
  "$PY" -m server --recipe-engine-smoke \
  --state /tmp/uvarsi-manual-recipe-smoke.json >/dev/null
rm -f /tmp/uvarsi-manual-recipe-smoke.json
'@ -replace "`r`n", "`n"
$releasePreflight | ssh jarvis 'set -eu; SCRIPT=$(mktemp /tmp/uvarsi-release-preflight.XXXXXX); trap ''rm -f "$SCRIPT"'' EXIT; tr -d ''\r'' > "$SCRIPT"; bash "$SCRIPT"'
Vyzaduj "receptovy library gate alebo izolovany smoke zlyhal pred prepnutim"
Ok "receptovy katalog a izolovany smoke presli pred prepnutim"

$paymentOffGate = @'
set -eu
. /opt/uvarsi/releases/manual-stage/hetzner/uvarsi-deploy-state.sh
uvarsi_require_payments_off
uvarsi_require_runtime_payments_off
'@ -replace "`r`n", "`n"
$paymentOffGate | ssh jarvis "tr -d '\r' > /tmp/uvarsi_payment_off_gate.sh; bash /tmp/uvarsi_payment_off_gate.sh"
Vyzaduj "oba platobne priznaky nie su explicitne vypnute v env subore alebo bezia v skutocnom procese"
Ok "oba platobne priznaky su pred zmenou zivej appky explicitne vypnute"

$bridgePreflight = @'
set -eu
. /opt/uvarsi/releases/manual-stage/hetzner/uvarsi-deploy-state.sh
if ! _uvarsi_require_official_offer_data; then
  _uvarsi_require_tesco_bridge_transport
fi
'@ -replace "`r`n", "`n"
$bridgePreflight | ssh jarvis "tr -d '\r' > /tmp/uvarsi_bridge_preflight.sh; bash /tmp/uvarsi_bridge_preflight.sh"
Vyzaduj "produkcia nema ani aktualne overene ponuky, ani platny Tesco bridge"
Ok "predzberova brana presla cez aktualne ponuky alebo overeny Tesco bridge"

ssh jarvis "set -eu; if [ ! -f /opt/uvarsi/uvarsi-recipe-engine.env ]; then umask 077; printf 'UVARSI_RECIPE_ENGINE=off\n' > /opt/uvarsi/uvarsi-recipe-engine.env.tmp; chmod 600 /opt/uvarsi/uvarsi-recipe-engine.env.tmp; mv /opt/uvarsi/uvarsi-recipe-engine.env.tmp /opt/uvarsi/uvarsi-recipe-engine.env; fi"
Vyzaduj "inicializacia receptoveho flagu zlyhala"

$backup | ssh jarvis "tr -d '\r' > /tmp/uvarsi_backup.sh; bash /tmp/uvarsi_backup.sh"
Vyzaduj "uplna zaloha Uvar.si suborov, jednotiek/stavov a heartbeat znacky zlyhala"
Ok "vsetky menene Uvar.si subory a jednotky zalohovane"

$script:LiveMutationStarted = $true
$install = @'
set -u
STAGE=/opt/uvarsi/releases/manual-stage
PRED=/opt/uvarsi/releases/manual-predosle
. "$STAGE/hetzner/uvarsi-deploy-state.sh" || exit 1
uvarsi_install_manual_release "$STAGE" "$PRED"
'@ -replace "`r`n", "`n"
$install | ssh jarvis "tr -d '\r' > /tmp/uvarsi_install.sh; bash /tmp/uvarsi_install.sh"
Vyzaduj "atomicka instalacia zo stagingu zlyhala"
Ok "staging je kompletne nainstalovany"
ssh jarvis "sed -i 's/\r//' /opt/uvarsi/dozorca.sh /opt/uvarsi/zaloha.sh /opt/uvarsi/uvarsi-deploy-state.sh /opt/uvarsi/recipe-engine-rollout.sh; chmod +x /opt/uvarsi/dozorca.sh /opt/uvarsi/zaloha.sh /opt/uvarsi/uvarsi-deploy-state.sh /opt/uvarsi/recipe-engine-rollout.sh"
Vyzaduj "normalizacia nainstalovanych shell skriptov zlyhala"

Krok "5/8  Sluzba uvarsi (bezi stale, prezije restart)"
ssh jarvis "set -eu; . /opt/uvarsi/uvarsi-deploy-state.sh; PRED_HEARTBEAT=`$(cat /opt/uvarsi/releases/manual-predosle/heartbeat.before); systemctl daemon-reload; systemctl enable uvarsi >/dev/null 2>&1; systemctl enable uvarsi-plan-worker >/dev/null 2>&1; systemctl restart uvarsi; systemctl restart uvarsi-plan-worker; systemctl is-active uvarsi >/dev/null; systemctl is-active uvarsi-plan-worker >/dev/null; uvarsi_wait_fresh_heartbeat `"`$PRED_HEARTBEAT`"; uvarsi_require_payments_off; uvarsi_require_runtime_payments_off"
if ($LASTEXITCODE -ne 0) {
  Zlyhaj "sluzba uvarsi alebo uvarsi-plan-worker po restarte nebezi"
}
Ok "sluzba aj worker bezia"

Krok "6/8  Zdielana infrastruktura ostava bez zmeny"
# Navrh configu vznika VEDLA ostreho suboru. Ostry Caddyfile sa nedotkne, kym
# navrh neprejde `caddy validate` ako samostatny prikaz (nie clanok rury -
# v rure je navratovy kod posledneho clanku, teda vzdy 0).
$py = @'
import sys
p = "/etc/caddy/Caddyfile"
novy = p + ".nove"
MAPA = "mapa.89.167.72.159.sslip.io"
s = open(p).read()
if MAPA not in s:
    sys.exit("CHYBA: v Caddyfile chyba site blok " + MAPA + " uz pred upravou - nerobim nic")
blok = """www.uvar.si, uvarsi.sk, www.uvarsi.sk, uvarsi.89.167.72.159.sslip.io {
	redir https://uvar.si{uri} permanent
}

uvar.si {
	encode gzip
	handle /api/* {
		reverse_proxy 127.0.0.1:8090
	}
	handle /app* {
		reverse_proxy 127.0.0.1:8090
	}
	handle /prihlasenie* {
		reverse_proxy 127.0.0.1:8090
	}
	handle /co-varit-tento-tyzden {
		reverse_proxy 127.0.0.1:8090
	}
	handle /lacny-jedalnicek {
		reverse_proxy 127.0.0.1:8090
	}
	handle /ako-varime-z-akcii {
		reverse_proxy 127.0.0.1:8090
	}
	handle /vop {
		reverse_proxy 127.0.0.1:8090
	}
	handle /ochrana-osobnych-udajov {
		reverse_proxy 127.0.0.1:8090
	}
	handle /cookies {
		reverse_proxy 127.0.0.1:8090
	}
	handle /odstupenie {
		reverse_proxy 127.0.0.1:8090
	}
	handle /reklamacie {
		reverse_proxy 127.0.0.1:8090
	}
	handle /pravne/* {
		reverse_proxy 127.0.0.1:8090
	}
	handle /robots.txt {
		reverse_proxy 127.0.0.1:8090
	}
	handle /sitemap.xml {
		reverse_proxy 127.0.0.1:8090
	}
	handle /static/fonts/* {
		header Cache-Control "public, max-age=31536000, immutable"
		reverse_proxy 127.0.0.1:8090
	}
	handle /static/subscription-profile.633662012b2f.js {
		header Cache-Control "public, max-age=31536000, immutable"
		reverse_proxy 127.0.0.1:8090
	}
	handle /static/* {
		reverse_proxy 127.0.0.1:8090
	}
	handle {
		root * /var/www/uvarsi
		file_server
	}
	handle_errors {
		@notfound expression {err.status_code} == 404
		handle @notfound {
			rewrite * /api/public/nenajdene
			reverse_proxy 127.0.0.1:8090
		}
	}
}"""
# Odstrani VSETKY bloky, ktore spominaju uvar.si / uvarsi.sk / uvarsi.<ip>.sslip.io
# (aj stare presmerovanie), inak Caddy hlasi "ambiguous site definition".
# Ostatne weby na serveri (napr. mapa.*) ostavaju nedotknute.
def bloky(text):
    """Vrati zoznam (zaciatok, koniec) top-level blokov { }."""
    out, i = [], 0
    while True:
        j = text.find("{", i)
        if j == -1:
            return out
        zac = text.rfind("\n", 0, j) + 1
        hlbka, k = 0, j
        while k < len(text):
            if text[k] == "{":
                hlbka += 1
            elif text[k] == "}":
                hlbka -= 1
                if hlbka == 0:
                    break
            k += 1
        if k >= len(text):
            return out
        out.append((zac, k + 1))
        i = k + 1

odstranene = 0
for zac, kon in reversed(bloky(s)):
    hlavicka = s[zac:s.find("{", zac)]
    if "uvar.si" in hlavicka or "uvarsi." in hlavicka:
        s = s[:zac] + s[kon:]
        odstranene += 1

s = s.rstrip() + "\n\n" + blok + "\n"
if MAPA not in s:
    sys.exit("CHYBA: uprava by odstranila site blok " + MAPA + " - nezapisujem nic")
open(novy, "w").write(s)
print("navrh caddy configu: %s (odstranenych starych blokov: %d)" % (novy, odstranene))
'@ -replace "`r`n", "`n"
$caddy = @'
set -eu
OSTRY=/etc/caddy/Caddyfile
NOVY=/etc/caddy/Caddyfile.nove
rm -f "$NOVY"
python3 /tmp/caddyfix.py
test -s "$NOVY"
grep -q "mapa.89.167.72.159.sslip.io" "$NOVY"
caddy validate --config /etc/caddy/Caddyfile.nove --adapter caddyfile
chmod --reference="$OSTRY" "$NOVY"
chown --reference="$OSTRY" "$NOVY"
ZALOHA="$OSTRY.zaloha-$(date +%Y%m%d-%H%M%S)"
cp -a "$OSTRY" "$ZALOHA"
mv "$NOVY" "$OSTRY"
if ! systemctl reload caddy; then
  echo "CHYBA: reload caddy zlyhal - vraciam poslednu funkcnu zalohu"
  cp -a "$ZALOHA" "$OSTRY"
  systemctl reload caddy || true
  exit 1
fi
echo "caddy OK (zaloha: $ZALOHA)"
'@ -replace "`r`n", "`n"
Ok "Caddy ostal nedotknuty"

Krok "7/8  Bezpecny rozvrh a ohraniceny produkcny zber"
# Tabulka `naroky` je jediny zaznam o tom, kto zaplatil - bez nocnej zalohy by
# ju strata disku zmazala nenavratne. Rekonciliacia dobehne platby, o ktorych sa
# appka z webhooku nikdy nedozvedela; bez nej je kazdy neprijaty webhook
# natrvalo strateny narok. Cron sa NEPREPISUJE naslepo: berie sa existujuci
# crontab a vyhadzuju sa z neho len nase riadky, takze zaznamy druhej appky na
# serveri (taktik-mapa) ostavaju nedotknute.
$cron = @'
set -eu
. /opt/uvarsi/uvarsi-deploy-state.sh
# Priamy riadok ostáva iba ako zhoda s dokumentáciou starších inštalácií:
# 0 0-1,5-21 * * * /opt/uvarsi/dozorca.sh >> /var/log/uvarsi.log 2>&1
touch /var/log/uvarsi.log /var/log/uvarsi-zaloha.log /var/log/uvarsi-platby.log
mkdir -p /var/backups/uvarsi
uvarsi_install_production_schedule
uvarsi_require_production_schedule
'@ -replace "`r`n", "`n"
$cron | ssh jarvis "tr -d '\r' > /tmp/uvarsi_cron_install.sh; bash /tmp/uvarsi_cron_install.sh"
Vyzaduj "bezpecny Uvar.si cron sa nepodarilo nainstalovat"
Ok "Uvar.si cron pouziva ohraniceny wrapper; ostatne zaznamy ostali zachovane"

# Živá aj testovacia ročná konfigurácia sa kontrolujú oddelene a bez vypísania
# hodnôt. Kým sú platby vypnuté, neúplný zoznam je viditeľná poznámka a
# readiness drží checkout zatvorený. Zapnuté platby s chýbajúcim kľúčom sú
# neprijateľné.
$platbyCheck = @'
set -u
F=/opt/uvarsi/uvarsi.env
CHYBAJU=0
for k in LEMON_API_KEY LEMON_WEBHOOK_SECRET LEMON_STORE_ID \
  LEMON_SUBSCRIPTION_VARIANT_ID LEMON_FOUNDER_DISCOUNT_ID \
  LEMON_FOUNDER_DISCOUNT_CODE LEMON_TEST_API_KEY \
  LEMON_TEST_WEBHOOK_SECRET LEMON_TEST_STORE_ID \
  LEMON_TEST_SUBSCRIPTION_VARIANT_ID LEMON_TEST_FOUNDER_DISCOUNT_ID \
  LEMON_TEST_FOUNDER_DISCOUNT_CODE \
  LEMON_TEST_LIFECYCLE_PROBE_VARIANT_ID \
  LEMON_TEST_LIFECYCLE_PROBE_WEBHOOK_SECRET \
  LEMON_TEST_LIFECYCLE_PROBE_PRICE_CENTS \
  UVARSI_PAYMENT_SMOKE_SIGNING_SECRET; do
  if grep -Eq "^[[:space:]]*(export[[:space:]]+)?${k}=[^[:space:]]" "$F"; then
    echo "  $k: pritomny"
  else
    echo "  $k: chyba"
    CHYBAJU=1
  fi
done
if grep -Eqi "^[[:space:]]*(export[[:space:]]+)?PLATBY_ZAPNUTE=[[:space:]]*[\"']?(1|true|ano|yes|on)" "$F"; then
  echo "  PLATBY_ZAPNUTE: zapnute"
  if [ "$CHYBAJU" -ne 0 ]; then
    echo "CHYBA: platby su zapnute, ale chyba niektory LEMON_* kluc - neprijaty"
    echo "       webhook by sa uz nemal ako dobehnut a platba by sa stratila."
    exit 1
  fi
else
  echo "  PLATBY_ZAPNUTE: vypnute (neuplna konfiguracia checkout neotvori)"
fi
exit 0
'@ -replace "`r`n", "`n"
$platbyCheck | ssh jarvis "tr -d '\r' > /tmp/uvarsi_platby_check.sh; bash /tmp/uvarsi_platby_check.sh"
Vyzaduj "platby su zapnute, ale v uvarsi.env chyba niektory LEMON_* kluc"
Ok "platobne kluce overene"

# Prva zaloha hned pri nasadeni - nema zmysel cakat do 03:30 na overenie, ze to
# vobec funguje. Zaroven je to jediny okamih, kedy o pripadnom zlyhani vieme.
ssh jarvis "/opt/uvarsi/zaloha.sh"
Vyzaduj "prva zaloha databazy zlyhala - tabulka naroky by ostala bez zalohy"
Ok "prva zaloha databazy overena"

# Striktné aktuálne dáta sa kontrolujú až PO tomto ohraničenom behu. Prvý
# rollout tak môže nahradiť starý/agregátorový staging oficiálnymi zdrojmi;
# platby, bridge a bezpečný cron sú pritom overené ešte pred zberom.
$bootstrap = @'
set -eu
. /opt/uvarsi/uvarsi-deploy-state.sh
uvarsi_require_payments_off
uvarsi_require_runtime_payments_off
uvarsi_run_supervisor_bounded
uvarsi_require_production_readiness
'@ -replace "`r`n", "`n"
$bootstrap | ssh jarvis "tr -d '\r' > /tmp/uvarsi_bootstrap.sh; bash /tmp/uvarsi_bootstrap.sh"
Vyzaduj "ohraniceny zber alebo produkcna brana po zbere nepresli"
Ok "oficialny zber, blocek a produkcna brana presli"

Krok "8/8  Kontrola (caka na sluzbu; 500 a 502 su chyba, nie uspech)"
$verzia = (Get-Content "$B\VERSION" -Raw).Trim()
$check = @'
set -u
OCAKAVANE="${1:-}"
PRAH=30                     # rovnaky prah ako v hetzner/dozorca.sh
CHYBY=0
zle() { echo "  !! $*"; CHYBY=1; }

for i in $(seq 1 30); do
  curl -sf localhost:8090/api/health >/dev/null 2>&1 && break
  sleep 1
done

STAV=$(systemctl is-active uvarsi || true)
echo "sluzba: $STAV"
[ "$STAV" = "active" ] || zle "sluzba uvarsi nebezi"
STAV_WORKER=$(systemctl is-active uvarsi-plan-worker || true)
echo "worker: $STAV_WORKER"
[ "$STAV_WORKER" = "active" ] || zle "sluzba uvarsi-plan-worker nebezi"

skontroluj() {
  KOD=$(curl -s -o /dev/null -w "%{http_code}" "$1" || true)
  echo "$2: $KOD"
  [ "$KOD" = "200" ] || zle "$2 vratilo $KOD, ocakavam 200"
}
skontroluj https://uvar.si/app "appka"
skontroluj https://uvar.si/ "landing"
skontroluj https://uvar.si/api/public/landing "landing JSON"
skontroluj https://uvar.si/api/health "health"
skontroluj https://uvar.si/co-varit-tento-tyzden "verejna tyzdenna stranka"
skontroluj https://uvar.si/lacny-jedalnicek "lacny jedalnicek"
skontroluj https://uvar.si/ako-varime-z-akcii "ako varime z akcii"
skontroluj https://uvar.si/vop "VOP"
skontroluj https://uvar.si/ochrana-osobnych-udajov "ochrana osobnych udajov"
skontroluj https://uvar.si/cookies "cookies"
skontroluj https://uvar.si/odstupenie "odstupenie"
skontroluj https://uvar.si/reklamacie "reklamacie"
skontroluj https://uvar.si/pravne/vop.txt "VOP text"
skontroluj https://uvar.si/robots.txt "robots.txt"
skontroluj https://uvar.si/sitemap.xml "sitemap.xml"
skontroluj https://mapa.89.167.72.159.sslip.io/ "Taktik-mapa"

hlavicka_musi_obsahovat() {
  URL="$1"
  VZOR="$2"
  POPIS="$3"
  # FastAPI niektoré GET endpointy pri HEAD vracia ako 405. Potrebujeme
  # hlavičky skutočnej GET odpovede, nie podporu samostatnej HEAD metódy.
  HLAVICKY=$(curl -fsS -D - -o /dev/null "$URL" | tr -d '\r' || true)
  echo "$POPIS: kontrolujem hlavicky"
  printf '%s\n' "$HLAVICKY" | grep -qi "$VZOR" || zle "$POPIS nema hlavicku / vzor $VZOR"
}

hlavicka_musi_obsahovat https://uvar.si/app 'x-robots-tag: noindex' "app noindex"
hlavicka_musi_obsahovat https://uvar.si/static/fonts/manrope-400-800.7101939e.woff2 'cache-control: .*immutable' "font immutable cache"

skontroluj_presmerovanie() {
  URL="$1"
  POPIS="$2"
  HLAVICKY=$(curl -sSI --max-redirs 0 "$URL" | tr -d '\r' || true)
  KOD=$(printf '%s\n' "$HLAVICKY" | sed -n '1s#^HTTP/[^ ]* \([0-9][0-9]*\).*$#\1#p')
  LOCATION=$(printf '%s\n' "$HLAVICKY" | sed -n 's/^[Ll]ocation:[[:space:]]*//p' | head -1)
  echo "$POPIS: HTTP ${KOD:-0}, Location ${LOCATION:-?}; ocakavam Location: https://uvar.si/co-varit-tento-tyzden"
  if [ "$KOD" != "301" ] && [ "$KOD" != "308" ]; then
    zle "$POPIS nie je trvaly redirect (301 alebo 308)"
  fi
  [ "$LOCATION" = "https://uvar.si/co-varit-tento-tyzden" ] || zle "$POPIS stratil cestu alebo smeruje na nespravny host"
}

skontroluj_presmerovanie https://www.uvar.si/co-varit-tento-tyzden "www.uvar.si redirect"
skontroluj_presmerovanie https://uvarsi.sk/co-varit-tento-tyzden "uvarsi.sk redirect"
skontroluj_presmerovanie https://www.uvarsi.sk/co-varit-tento-tyzden "www.uvarsi.sk redirect"
skontroluj_presmerovanie https://uvarsi.89.167.72.159.sslip.io/co-varit-tento-tyzden "sslip redirect"

HEALTH=$(curl -s localhost:8090/api/health || true)

. /opt/uvarsi/uvarsi-deploy-state.sh || zle "bezpecnostny deploy modul sa neda nacitat"
uvarsi_require_payments_off || zle "platby nie su po nasadeni vypnute v env subore"
uvarsi_require_runtime_payments_off || zle "beziaci proces ma po nasadeni platby zapnute"
uvarsi_require_production_readiness || zle "produkčna brana Tesco/dat/bločka/služieb neprešla"

POCET=$(printf '%s' "$HEALTH" | /opt/uvarsi/venv/bin/python -c 'import json,sys; print(int(json.load(sys.stdin).get("pocet", 0)))' 2>/dev/null || echo 0)
echo "akcie: ${POCET:-0} (prah $PRAH)"
if [ "${POCET:-0}" -lt "$PRAH" ]; then
  zle "akcii je len ${POCET:-0}, dozorca ich vyzaduje aspon $PRAH - landing by hlasil obnovujeme"
fi

VYDANIE=$(printf '%s' "$HEALTH" | /opt/uvarsi/venv/bin/python -c 'import json,sys; print(json.load(sys.stdin).get("vydanie", ""))' 2>/dev/null || true)
echo "vydanie: ${VYDANIE:-?} (ocakavam ${OCAKAVANE:-?})"
if [ -n "$OCAKAVANE" ] && [ "$VYDANIE" != "$OCAKAVANE" ]; then
  zle "zive vydanie sa nezhoduje s lokalnym VERSION - prenos je len ciastocny"
fi

WORKER_ALIVE=$(printf '%s' "$HEALTH" | /opt/uvarsi/venv/bin/python -c 'import json,sys; queue=json.load(sys.stdin).get("plan_queue", {}); print("true" if queue.get("worker_alive") is True else "false")' 2>/dev/null || echo false)
echo "worker heartbeat: ${WORKER_ALIVE:-false}"
[ "$WORKER_ALIVE" = "true" ] || zle "uvarsi-plan-worker nema cerstvy heartbeat"

exit $CHYBY
'@ -replace "`r`n", "`n"
$stav = $check | ssh jarvis "tr -d '\r' > /tmp/check.sh; bash /tmp/check.sh '$verzia'"
$kodKontroly = $LASTEXITCODE
$stav | ForEach-Object { Write-Host "  $_" }
if ($kodKontroly -ne 0) {
  Zlyhaj "kontrola po nasadeni nepresla - diagnostika na serveri: journalctl -u uvarsi -n 40 --no-pager"
}

ssh jarvis "nohup /opt/uvarsi/recipe-engine-rollout.sh >> /var/log/uvarsi-recipe-rollout.log 2>&1 </dev/null &"
Vyzaduj "autonomny receptovy rollout sa nepodarilo spustit"
Ok "autonomny receptovy rollout bezi na serveri"

Write-Host "`nHOTOVO - vydanie $verzia." -ForegroundColor Green
Write-Host "  Appka:   https://uvarsi.89.167.72.159.sslip.io/app"
Write-Host "  Landing: https://uvarsi.89.167.72.159.sslip.io/"
Write-Host "`nPrihlasovaci odkaz (kym nemame SMTP): .\odkaz.ps1" -ForegroundColor Yellow
