#!/bin/bash
# Uvar.si — SAMOPULL: server si sám sťahuje nové vydania.
#
# Beží z cronu každých 10 minút. Stiahne release.zip z odkazu v samopull.env,
# porovná kontrolný súčet s tým, čo je nasadené, a ak je nový:
#   1. rozbalí do /opt/uvarsi/releases/<sha>
#   2. spustí testy (import-check + zdravie appky na dočasnom porte)
#   3. až potom prepne ostrú verziu a reštartuje službu
#   4. ak zdravie po prepnutí nesedí, VRÁTI predošlú verziu a upozorní
#
# Zámerne NEMENÍ: Caddy config, cron, uvarsi.env, databázu, ani inú appku
# na serveri (taktik-mapa). Tie ostávajú výhradne v rukách človeka.
#
# Vypnutie: zmaž riadok so samopull z `crontab -e`, alebo zruš zdieľaný odkaz.
#
# Inštalácia (cron):
#   */10 * * * * /opt/uvarsi/samopull.sh >> /var/log/uvarsi-pull.log 2>&1

set -u
DIR=/opt/uvarsi
CFG="$DIR/samopull.env"
REL="$DIR/releases"
STAV="$DIR/.nasadene_sha"
# Vydanie, ktoré neprešlo a bolo vrátené. Rovnaký commit sa už neskúša znova
# každých 10 minút (reštart appky, migrácie a dozorca pri každom pokuse);
# ďalší pokus príde až s novým commitom.
ODMIETNUTE="$DIR/.odmietnute_sha"
PY="${UVARSI_PY:-$DIR/venv/bin/python}"
# Súkromná téma upozornení žije iba na serveri v súbore ntfy_topic (jeden
# riadok, nie v gite). Verejná predvolená téma je len núdzová záloha.
NTFY_TOPIC_SUBOR=$( [ -r "$DIR/ntfy_topic" ] && head -n1 "$DIR/ntfy_topic" | tr -cd 'A-Za-z0-9_-' )
NTFY="${UVARSI_NTFY_TOPIC:-${NTFY_TOPIC_SUBOR:-uvarsi-jarvis-8f3a2c}}"
LOCK=/var/lock/uvarsi-samopull.lock

log(){ echo "[$(date '+%F %T')] SAMOPULL: $*"; }
notify(){ curl -s --max-time 15 -H "Title: $1" -d "$2" "https://ntfy.sh/$NTFY" >/dev/null 2>&1 || true; }

uvarsi_runtime_assets_current() {
  while IFS='|' read -r source_path installed_name; do
    [ -n "$source_path" ] || continue
    [ -f "$ZDROJ/$source_path" ] || return 1
    [ -f "$DIR/$installed_name" ] || return 1
    cmp -s "$ZDROJ/$source_path" "$DIR/$installed_name" || return 1
  done <<'EOF'
hetzner/refresh_blocek.py|refresh_blocek.py
hetzner/recepty.py|recepty.py
hetzner/dozorca.sh|dozorca.sh
hetzner/zaloha.sh|zaloha.sh
hetzner/payment-smoke.py|payment-smoke.py
hetzner/payment-lifecycle-probe.py|payment-lifecycle-probe.py
hetzner/uvarsi-deploy-state.sh|uvarsi-deploy-state.sh
hetzner/uvarsi_cloudflare_worker.py|uvarsi_cloudflare_worker.py
hetzner/uvarsi_tesco_bridge_repair.py|uvarsi_tesco_bridge_repair.py
cloudflare/tesco-bridge/src/worker.js|tesco-bridge-worker.js
hetzner/recipe-engine-rollout.sh|recipe-engine-rollout.sh
hetzner/recipe-engine.target|recipe-engine.target
hetzner/samopull.sh|samopull.sh
EOF
}

# jeden beh naraz (sťahovanie + testy môžu trvať)
exec 9>"$LOCK" || exit 0
flock -n 9 || exit 0

[ -f "$CFG" ] || { log "chýba $CFG — samopull nie je nastavený"; exit 0; }
# Config sa ZÁMERNE nenačítava cez `.` — v URL býva `&`, ktoré by bash bral ako
# "spusti na pozadí" a premenná by sa nastavila len v podprocese.
RELEASE_URL=$(sed -n 's/^[[:space:]]*RELEASE_URL=//p' "$CFG" | head -1 \
              | sed -e 's/^["'"'"']//' -e 's/["'"'"']$//' -e 's/[[:space:]]*$//')
[ -n "$RELEASE_URL" ] || { log "v $CFG chýba RELEASE_URL"; exit 1; }

TMP=$(mktemp -d /tmp/uvarsi-pull.XXXXXX) || exit 1

# Každý 10-minútový beh samopullu zároveň skontroluje slovenský deň. Nezávisí
# od časovej zóny hostiteľa ani od toho, či sa podarilo stiahnuť nové vydanie.
# Na pozadí, aby dlhší zber nezdržal samopull; vlastné zámky bránia súbehu.
SAMOPULL_VRATENE=0
spusti_kontrolu_dna() {
  [ "$SAMOPULL_VRATENE" -eq 0 ] || return 0
  [ -f "$DIR/app/zmena_dna.py" ] || return 0
  [ -f "$DIR/uvarsi-deploy-state.sh" ] || return 0
  grep -q '^    run-day-change)' "$DIR/uvarsi-deploy-state.sh" 2>/dev/null || return 0
  local ciel_log=/var/log/uvarsi.log
  if [ -w "$ciel_log" ]; then
    nohup /bin/bash "$DIR/uvarsi-deploy-state.sh" run-day-change \
      >> "$ciel_log" 2>&1 < /dev/null 9>&- &
  else
    nohup /bin/bash "$DIR/uvarsi-deploy-state.sh" run-day-change \
      < /dev/null 9>&- &
  fi
  return 0
}
samopull_ukonci() {
  local rc=$?
  rm -rf "$TMP"
  spusti_kontrolu_dna || true
  exit "$rc"
}
trap samopull_ukonci EXIT

# --- 1. stiahni najnovší kód (git) ---
ZDROJ="$DIR/zdroj"
# Vetva sa dá zmeniť na serveri v samopull.env (RELEASE_BRANCH=...) alebo
# dočasne v prostredí cronu, bez editácie tohto skriptu.
CFG_BRANCH=$(sed -n 's/^[[:space:]]*RELEASE_BRANCH=//p' "$CFG" | head -1)
# Volitelne uvodzovky v samopull.env sa odstrania bez vnoreneho sed kvokovania.
CFG_BRANCH=${CFG_BRANCH%\"}
CFG_BRANCH=${CFG_BRANCH#\"}
CFG_BRANCH=${CFG_BRANCH%\'}
CFG_BRANCH=${CFG_BRANCH#\'}
VETVA="${RELEASE_BRANCH:-$CFG_BRANCH}"
VETVA="${VETVA:-main}"
if [ ! -d "$ZDROJ/.git" ]; then
  log "prvé stiahnutie z $RELEASE_URL"
  rm -rf "$ZDROJ"
  git clone --quiet --depth 1 --branch "$VETVA" "$RELEASE_URL" "$ZDROJ" || {
    log "git clone zlyhal"; exit 1; }
else
  git -C "$ZDROJ" fetch --quiet --depth 1 origin "$VETVA" || {
    log "git fetch zlyhal (skúsim o 10 minút)"; exit 1; }
  git -C "$ZDROJ" reset --quiet --hard "origin/$VETVA" || {
    log "git reset zlyhal"; exit 1; }
fi

SHA=$(git -C "$ZDROJ" rev-parse HEAD)
if [ -f "$ODMIETNUTE" ] && [ "$(cat "$ODMIETNUTE")" = "$SHA" ]; then
  exit 0
fi
if [ -f "$STAV" ] && [ "$(cat "$STAV")" = "$SHA" ]; then
  uvarsi_runtime_assets_current && exit 0
  log "rovnaké vydanie nemá úplné runtime súbory — opravujem ho"
fi

# Nové vydanie neprepínaj pod rozbehnutou kontrolou zmeny dňa.
if [ -e "$DIR/.zmena_dna.lock" ]; then
  if ! ( exec 8>>"$DIR/.zmena_dna.lock" && flock -n 8 ); then
    log "prebieha kontrola zmeny dňa — nasadenie odkladám o 10 minút"
    exit 0
  fi
fi

log "nová verzia ${SHA:0:8} — pripravujem"
CIEL="$REL/${SHA:0:12}"
rm -rf "$CIEL"; mkdir -p "$CIEL"
RELEASE_ARCHIVE="$TMP/release.tar"
tar -C "$ZDROJ" --exclude='./app/catalog' -cf "$RELEASE_ARCHIVE" . || {
  log "archív vydania sa nepodarilo pripraviť"; exit 1; }
tar -C "$CIEL" -xf "$RELEASE_ARCHIVE" || {
  log "kópiu sa nepodarilo pripraviť"; exit 1; }
rm -f "$RELEASE_ARCHIVE" || {
  log "dočasný archív vydania sa nepodarilo odstrániť"; exit 1; }
mkdir -p "$CIEL/app/catalog/recipes" || {
  log "runtime katalóg sa nepodarilo pripraviť"; exit 1; }
for catalog_asset in ingredients.json recipe_sources.json slovak_ingredient_forms.json recipes/manifest.json; do
  [ -f "$ZDROJ/app/catalog/$catalog_asset" ] && \
    [ -s "$ZDROJ/app/catalog/$catalog_asset" ] || {
      log "zdrojový katalóg nemá platný $catalog_asset"; exit 1; }
  cp -a "$ZDROJ/app/catalog/$catalog_asset" "$CIEL/app/catalog/$catalog_asset" || {
    log "runtime katalóg $catalog_asset sa nepodarilo pripraviť"; exit 1; }
done
for recept in "$ZDROJ"/app/catalog/recipes/*.json; do
  [ -e "$recept" ] || continue
  RECEPT_NAZOV="${recept##*/}"
  [ "$RECEPT_NAZOV" = "manifest.json" ] && continue
  [[ "$RECEPT_NAZOV" =~ ^[a-z0-9_-]+\.json$ ]] || {
    log "zdrojový receptový JSON má nebezpečný názov: $RECEPT_NAZOV"; exit 1; }
  [ -f "$recept" ] && [ -s "$recept" ] || {
    log "zdrojový receptový JSON nie je platný súbor: $RECEPT_NAZOV"; exit 1; }
  cp -a "$recept" "$CIEL/app/catalog/recipes/$RECEPT_NAZOV" || {
    log "receptový JSON $RECEPT_NAZOV sa nepodarilo pripraviť"; exit 1; }
done
# Windows môže do gitu uložiť CRLF; shell skripty musia mať LF, inak je shebang rozbitý
sed -i 's/\r//' "$CIEL"/hetzner/*.sh 2>/dev/null || true

# --- 2. overenie PRED prepnutím ---
# a) všetky moduly sa dajú naimportovať
if ! "$PY" -c "import argon2, webauthn" >/dev/null 2>&1; then
  log "auth závislosti chýbajú — vydanie NEPREPÍNAM"
  exit 1
fi
if ! (cd "$CIEL/app" && UVARSI_URL=https://uvar.si UVARSI_VERSION_FILE="$CIEL/VERSION" \
      "$PY" -c "import server" >/dev/null 2>"$TMP/import.err"); then
  log "import zlyhal — vydanie NEPREPÍNAM:"; sed 's/^/    /' "$TMP/import.err" | tail -5
  notify "Uvar.si: vydanie odmietnuté" "Nové vydanie sa nedá naimportovať, ostáva bežať staré."
  exit 1
fi
# b) povinné súbory
for f in app/server.py app/config.py app/auth_data.py app/account_data.py app/customer_requests.py app/operator_profile.py app/legal_pages.py app/platby.py app/predplatne.py app/rekonciliacia.py app/payment_readiness.py app/payment_smoke_marker.py app/subscription_lifecycle_probe.py app/source_policy.py app/public_pages.py app/landing_static.py app/plan_jobs.py app/plan_calendar.py app/plan_shortlist.py app/plan_worker.py app/predpocet.py app/deterministic_plan.py app/ingredient_catalog.py app/library_gate.py app/quantity_math.py app/recipe_catalog.py app/recipe_matcher.py app/recipe_provenance.py app/recipe_workflow.py app/regular_purchase.py app/recipe_renderer.py app/static/app.html app/static/subscription-profile.633662012b2f.js app/catalog/ingredients.json app/catalog/recipe_sources.json app/catalog/slovak_ingredient_forms.json app/catalog/recipes/manifest.json hetzner/uvarsi.service hetzner/uvarsi-plan-worker.service hetzner/uvarsi-deploy-state.sh hetzner/uvarsi_cloudflare_worker.py hetzner/uvarsi_tesco_bridge_repair.py cloudflare/tesco-bridge/src/worker.js hetzner/payment-smoke.py hetzner/payment-lifecycle-probe.py hetzner/recipe-engine-rollout.sh hetzner/recipe-engine.target VERSION index.html sw.js; do
  [ -f "$CIEL/$f" ] && [ -s "$CIEL/$f" ] || { log "vo vydaní chýba platný $f — NEPREPÍNAM"; \
    notify "Uvar.si: neúplné vydanie" "Chýba $f."; exit 1; }
done
RECEPT_JSON_NAJDENY=0
for recept in "$CIEL"/app/catalog/recipes/*.json; do
  [ -e "$recept" ] || continue
  RECEPT_NAZOV="${recept##*/}"
  [ "$RECEPT_NAZOV" = "manifest.json" ] && continue
  [[ "$RECEPT_NAZOV" =~ ^[a-z0-9_-]+\.json$ ]] || {
    log "vo vydaní je receptový JSON s nebezpečným názvom: $RECEPT_NAZOV — NEPREPÍNAM"
    notify "Uvar.si: neúplné vydanie" "Neplatný názov receptového JSON."
    exit 1
  }
  if [ -f "$recept" ] && [ -s "$recept" ]; then
    RECEPT_JSON_NAJDENY=1
  fi
done
[ "$RECEPT_JSON_NAJDENY" -eq 1 ] || {
  log "vo vydaní chýba receptový JSON — NEPREPÍNAM"
  notify "Uvar.si: neúplné vydanie" "Chýba receptový JSON."
  exit 1
}
if ! (cd "$CIEL" && UVARSI_RECIPE_ENGINE=off "$PY" -m app.library_gate >/dev/null); then
  log "receptový library gate zlyhal — NEPREPÍNAM"
  notify "Uvar.si: vydanie odmietnuté" "Receptový katalóg neprešiel kontrolou."
  exit 1
fi
PREFLIGHT_SMOKE="$TMP/recipe-engine-preflight-smoke.json"
rm -f "$PREFLIGHT_SMOKE"
if ! (cd "$CIEL/app" && \
      UVARSI_URL=https://uvar.si UVARSI_VERSION_FILE="$CIEL/VERSION" \
      UVARSI_RECIPE_ENGINE=on PLATBY_ZAPNUTE=0 UVARSI_PAYMENTS_ENABLED=0 \
      UVARSI_RECIPE_SMOKE_STATE="$PREFLIGHT_SMOKE" \
      "$PY" -m server --recipe-engine-smoke --preflight-legacy-offers \
      --state "$PREFLIGHT_SMOKE" \
      >/dev/null 2>"$TMP/recipe-smoke.err"); then
  log "izolovaný deterministický smoke zlyhal — NEPREPÍNAM"
  notify "Uvar.si: vydanie odmietnuté" "Deterministický plán neprešiel izolovaným smoke testom."
  exit 1
fi
rm -f "$PREFLIGHT_SMOKE" "$TMP/recipe-smoke.err"

# c) release sa smie dotknúť živej appky iba s explicitne vypnutými platbami
. "$CIEL/hetzner/uvarsi-deploy-state.sh" || {
  log "bezpečnostný deploy modul sa nedá načítať — NEPREPÍNAM"; exit 1; }
uvarsi_require_payments_off || {
  log "oba platobné príznaky nie sú jednoznačne vypnuté — NEPREPÍNAM"
  notify "Uvar.si: vydanie odmietnuté" "Pred nasadením musia byť oba platobné príznaky explicitne vypnuté."
  exit 1
}

# Mená ročnej live/test konfigurácie patria do release kontraktu, hodnoty však
# ostávajú iba v serverovom env súbore. Chýbajúce nastavenie pri OFF režime
# neblokuje bezpečné nasadenie kódu; readiness aj tak nepovolí nový checkout.
ANNUAL_CONFIG_MISSING=0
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
  if ! _uvarsi_env_value "$k" >/dev/null; then
    log "ročné platobné nastavenie chýba: $k"
    ANNUAL_CONFIG_MISSING=1
  fi
done
if [ "$ANNUAL_CONFIG_MISSING" -ne 0 ]; then
  log "ročná platobná konfigurácia nie je kompletná; checkout ostáva zatvorený"
fi

# --- 3. záloha aktuálneho stavu a prepnutie ---
PRED="$REL/predosle"
uvarsi_snapshot "$PRED" || { log "záloha appky, worker stavu alebo heartbeat značky zlyhala — NEPREPÍNAM"; exit 1; }
uvarsi_snapshot_supervisor_schedule "$PRED" || {
  log "záloha Uvar.si rozvrhu dozorcu zlyhala — NEPREPÍNAM"; exit 1; }
cp -a "/var/www/uvarsi/index.html" "$PRED/index.html" || {
  log "záloha živého index.html zlyhala — NEPREPÍNAM"; exit 1; }
cp -a "/var/www/uvarsi/sw.js" "$PRED/sw.js" || {
  log "záloha živého sw.js zlyhala — NEPREPÍNAM"; exit 1; }
for f in refresh_blocek.py recepty.py dozorca.sh zaloha.sh payment-smoke.py payment-lifecycle-probe.py uvarsi_cloudflare_worker.py uvarsi_tesco_bridge_repair.py tesco-bridge-worker.js recipe-engine-rollout.sh recipe-engine.target; do
  if [ -f "$DIR/$f" ]; then
    cp -a "$DIR/$f" "$PRED/$f" || { log "záloha $f zlyhala — NEPREPÍNAM"; exit 1; }
  else
    : > "$PRED/$f.absent" || { log "záloha neprítomnosti $f zlyhala — NEPREPÍNAM"; exit 1; }
  fi
done

nasad_z() {   # $1 = adresár s vydaním
  uvarsi_install_core "$1" "$PRED" || return $?
  # webový koreň — landing a service worker (bez toho sa stránka nikdy neobnoví)
  cp -a "$1/index.html" "/var/www/uvarsi/index.html" || return 1
  cp -a "$1/sw.js" "/var/www/uvarsi/sw.js" || return 1
  [ ! -f "$1/hetzner/refresh_blocek.py" ] || cp -a "$1/hetzner/refresh_blocek.py" "$DIR/refresh_blocek.py" || return 1
  TODAY_SK=$(TZ=Europe/Bratislava date +%F) || return 1
  "$PY" -u "$DIR/refresh_blocek.py" --publish-html \
    /var/lib/uvarsi/landing_data.json /var/www/uvarsi/index.html "$TODAY_SK" || return 1
  [ ! -f "$1/hetzner/recepty.py" ] || cp -a "$1/hetzner/recepty.py" "$DIR/recepty.py" || return 1
  [ ! -f "$1/hetzner/dozorca.sh" ] || { cp -a "$1/hetzner/dozorca.sh" "$DIR/dozorca.sh" && chmod +x "$DIR/dozorca.sh"; } || return 1
  [ ! -f "$1/hetzner/zaloha.sh" ] || { cp -a "$1/hetzner/zaloha.sh" "$DIR/zaloha.sh" && chmod +x "$DIR/zaloha.sh"; } || return 1
  cp -a "$1/hetzner/payment-smoke.py" "$DIR/payment-smoke.py" || return 1
  chmod +x "$DIR/payment-smoke.py" || return 1
  cp -a "$1/hetzner/payment-lifecycle-probe.py" "$DIR/payment-lifecycle-probe.py" || return 1
  chmod +x "$DIR/payment-lifecycle-probe.py" || return 1
  cp -a "$1/hetzner/uvarsi_cloudflare_worker.py" "$DIR/uvarsi_cloudflare_worker.py" || return 1
  chmod 0755 "$DIR/uvarsi_cloudflare_worker.py" || return 1
  cp -a "$1/hetzner/uvarsi_tesco_bridge_repair.py" "$DIR/uvarsi_tesco_bridge_repair.py" || return 1
  chmod 0755 "$DIR/uvarsi_tesco_bridge_repair.py" || return 1
  cp -a "$1/cloudflare/tesco-bridge/src/worker.js" "$DIR/tesco-bridge-worker.js" || return 1
  chmod 0644 "$DIR/tesco-bridge-worker.js" || return 1
  cp -a "$1/hetzner/recipe-engine-rollout.sh" "$DIR/recipe-engine-rollout.sh" || return 1
  chmod +x "$DIR/recipe-engine-rollout.sh" || return 1
  cp -a "$1/hetzner/recipe-engine.target" "$DIR/recipe-engine.target" || return 1
  if [ ! -f "$DIR/uvarsi-recipe-engine.env" ]; then
    (umask 077; printf 'UVARSI_RECIPE_ENGINE=off\n' > "$DIR/uvarsi-recipe-engine.env") || return 1
  fi
  [ ! -f "$1/hetzner/samopull.sh" ] || cp -a "$1/hetzner/samopull.sh" "$DIR/samopull.sh.novy" || return 1
  cp -a "$1/hetzner/uvarsi-deploy-state.sh" "$DIR/uvarsi-deploy-state.sh" || return 1
  chmod +x "$DIR/uvarsi-deploy-state.sh" || return 1
  systemctl enable uvarsi >/dev/null 2>&1 || return 1
  systemctl enable uvarsi-plan-worker >/dev/null 2>&1 || return 1
}

zdravie() {   # čaká max 30 s na živú appku
  for _ in $(seq 1 30); do
    curl -fsS --max-time 5 localhost:8090/api/health >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}

spusti_worker() {
  systemctl restart uvarsi-plan-worker && systemctl is-active --quiet uvarsi-plan-worker
}

# Zálohovanie nemení živú appku. Ak už server drží aktuálne, navzájom zhodné
# a oficiálne ponuky všetkých troch reťazcov, dostupnosť transportného bridge
# nie je podmienkou nasadenia aplikačnej opravy. Bridge ostáva povinný pred
# každým zberom, ktorý má chýbajúce dáta doplniť.
COLLECTION_DEFERRED=0
if ! _uvarsi_require_official_offer_data; then
  _uvarsi_require_tesco_bridge_transport || {
    BRIDGE_REASON=${UVARSI_BRIDGE_FAILURE_REASON:-unknown}
    COLLECTION_DEFERRED=1
    log "zber je dočasne odložený ($BRIDGE_REASON) — aplikačný kód môžem nasadiť"
  }
fi
uvarsi_require_runtime_payments_off || {
  log "bežiaca appka nemá jednoznačný stav platieb — NEPREPÍNAM"
  notify "Uvar.si: vydanie odmietnuté" "Živý proces musí mať platby jednoznačne vypnuté, alebo potvrdenú ostrú prevádzku platieb."
  exit 1
}

# Boli dáta kompletné ešte PRED prepnutím? Ak nie, nové vydanie ich nemohlo
# pokaziť — vrátenie by len zablokovalo práve tú opravu, ktorá ich má dať do
# poriadku (7. 10.: oprava zaseknutého Tesca sa vracala znova a znova).
PRED_DATA_READY=0
if _uvarsi_require_collection_readiness >/dev/null 2>&1; then
  PRED_DATA_READY=1
fi

log "prepínam na $SHA"
LIVE_MUTATION=0
if nasad_z "$CIEL" && uvarsi_migrate_release "$CIEL" && \
    systemctl restart uvarsi && uvarsi_require_payments_off; then
  LIVE_MUTATION=1
fi
PRED_HEARTBEAT=$(cat "$PRED/heartbeat.before" 2>/dev/null || true)
if [ "$LIVE_MUTATION" -eq 1 ] && zdravie && \
    uvarsi_require_runtime_payments_off && spusti_worker && \
    uvarsi_wait_fresh_heartbeat "$PRED_HEARTBEAT" && \
    uvarsi_require_payments_off && uvarsi_require_runtime_payments_off && \
    uvarsi_install_supervisor_schedule; then
  DATA_READY=0
  # Po prepnutí spusti už PRÁVE NASADENÝ dozor a jeho readiness bránu.
  # Funkcie sourcnuté na začiatku tohto dlhého procesu patria predošlému
  # vydaniu a pri zmene dátových pravidiel by boli o jednu verziu pozadu.
  if UVARSI_CODE_DEPLOY=1 "$UVARSI_BASH" "$DIR/uvarsi-deploy-state.sh" run-supervisor && \
      "$UVARSI_BASH" "$DIR/uvarsi-deploy-state.sh" check-readiness; then
    DATA_READY=1
  fi
  if uvarsi_require_code_deploy_readiness && {
      [ "$DATA_READY" -eq 1 ] || [ "$COLLECTION_DEFERRED" -eq 1 ] || \
        [ "$PRED_DATA_READY" -eq 0 ]
    }; then
    echo "$SHA" > "$STAV"
    rm -f "$ODMIETNUTE"
    # Staré vydania (adresáre s 12-znakovým SHA) inak plnia disk donekonečna.
    # Necháme 10 najnovších; aktuálne vydanie a zálohy návratu sa nemažú.
    ls -1dt "$REL"/*/ 2>/dev/null | while IFS= read -r stare; do
      stare=${stare%/}
      case "${stare##*/}" in
        [0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]) printf '%s\n' "$stare" ;;
      esac
    done | grep -vxF "$CIEL" | tail -n +10 | while IFS= read -r stare; do
      rm -rf -- "$stare" && log "staré vydanie zmazané: ${stare##*/}"
    done
    # samopull sa aktualizuje až po úspechu, aby sa nezmenil pod vlastnými nohami
    [ -f "$DIR/samopull.sh.novy" ] && mv "$DIR/samopull.sh.novy" "$DIR/samopull.sh" && chmod +x "$DIR/samopull.sh"
    VER=$(cat "$DIR/VERSION" 2>/dev/null || echo "?")
    log "OK — nasadené vydanie $VER ($SHA)"
    if [ "$DATA_READY" -eq 1 ]; then
      log "dozorca prešiel ohraničeným behom a je naplánovaný iba cez bezpečný wrapper"
      UVARSI_NOTIFY_URL="https://ntfy.sh/$NTFY" nohup "$DIR/recipe-engine-rollout.sh" >> /var/log/uvarsi-recipe-rollout.log 2>&1 &
      log "autonómny receptový rollout spustený na pozadí"
      notify "Uvar.si nasadené" "Vydanie $VER je živé. Appka aj aktuálny bloček odpovedajú."
    else
      log "kód je nasadený, obnova bločka pokračuje"
      notify "Uvar.si kód nasadený" "Vydanie $VER je živé; obnova bločka pokračuje autonómne."
    fi
    exit 0
  fi
fi

# --- 4. neúspech → návrat ---
SAMOPULL_VRATENE=1
log "nasadenie alebo čerstvý heartbeat zlyhali — VRACIAM predošlú verziu"
NAVRAT_OK=1
rm -f "$DIR/samopull.sh.novy" || NAVRAT_OK=0
uvarsi_restore "$PRED" || { log "rollback appky alebo worker stavu zlyhal"; NAVRAT_OK=0; }
uvarsi_restore_supervisor_schedule "$PRED" || {
  log "rollback Uvar.si rozvrhu dozorcu zlyhal"; NAVRAT_OK=0; }
cp -a "$PRED/index.html" "/var/www/uvarsi/index.html" || {
  log "rollback index.html zlyhal"; NAVRAT_OK=0; }
cp -a "$PRED/sw.js" "/var/www/uvarsi/sw.js" || {
  log "rollback sw.js zlyhal"; NAVRAT_OK=0; }
for f in refresh_blocek.py recepty.py dozorca.sh zaloha.sh payment-smoke.py payment-lifecycle-probe.py uvarsi_cloudflare_worker.py uvarsi_tesco_bridge_repair.py tesco-bridge-worker.js recipe-engine-rollout.sh recipe-engine.target; do
  if [ -f "$PRED/$f" ]; then
    cp -a "$PRED/$f" "$DIR/$f" || { log "rollback $f zlyhal"; NAVRAT_OK=0; }
  elif [ -f "$PRED/$f.absent" ]; then
    rm -f "$DIR/$f" || { log "rollback neprítomnosti $f zlyhal"; NAVRAT_OK=0; }
  else
    log "rollback značka pre $f chýba"; NAVRAT_OK=0
  fi
done
echo "$SHA" > "$ODMIETNUTE" || log "značku odmietnutého vydania sa nepodarilo zapísať"
if [ "$NAVRAT_OK" -eq 1 ] && zdravie; then
  log "predošlá verzia beží"
  notify "Uvar.si: vydanie vrátené" "Nové vydanie ${SHA:0:8} neprešlo, beží predošlá verzia. Appka je v poriadku; rovnaký commit už neskúšam, čakám na opravu."
else
  log "ani predošlá verzia nenabehla — potrebný zásah"
  notify "Uvar.si: POTREBUJEM ŤA" "Appka nebeží ani po návrate na predošlú verziu. Treba zásah."
fi
exit 1
