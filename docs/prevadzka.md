# Auth v3 rollout runbook

This is the canonical auth-v3 rollout procedure for Uvar.si. Task 10 creates
and reviews this local runbook and its smoke helper only. The production
benchmark, backup, release, flag change, and activation belong to the release
controller and require separate approval.

## Non-negotiable guardrails

- Payments stay OFF (`PLATBY_ZAPNUTE=0`) for the entire rollout.
- Do not edit, reload, restart, or stop Caddy, Taktik-mapa, timers, or any
  unrelated service. Read-only status and HTTP checks are allowed. The standard
  Uvar deployment is the only release step allowed to control both Uvar
  services and its own bounded supervisor cron row; it preserves all unrelated
  cron rows. Flag activation and rollback restart only uvarsi.
- Do not run `nasad.ps1`; it has a wider operational scope than this rollout.
- Do not print or capture e-mail addresses, passwords, cookies, tokens,
  response bodies from authenticated endpoints, environment values, or PII.
- Use a separate test account. Keep one existing old session open from before
  deployment, and do not use it for the mutating smoke.
- Every stage ends in a STOP GATE. Stop immediately on a failed or ambiguous
  check. Do not continue on partial evidence.

## Stage 1 — Preflight dependencies and baseline

The controller records the candidate commit and release directory without
publishing either. Confirm that `requirements-auth.txt` is from that exact
candidate. Install it into the existing venv before any release is pushed or
activated:

```bash
sudo /opt/uvarsi/venv/bin/python -m pip install --disable-pip-version-check \
  -r "$RELEASE/requirements-auth.txt"
/opt/uvarsi/venv/bin/python -c 'import argon2, webauthn; print("auth imports: ok")'
```

Perform these read-only baseline checks:

```bash
curl -fsS --max-time 10 https://uvar.si/api/health | \
  /opt/uvarsi/venv/bin/python -c 'import json,sys; d=json.load(sys.stdin); assert d.get("vydanie") and d.get("tyzden"); print("health shape: ok")'
curl -fsS --max-time 10 -o /dev/null https://uvar.si/co-varit-tento-tyzden
curl -fsS --max-time 10 -o /dev/null https://mapa.89.167.72.159.sslip.io/
grep -Eq '^[[:space:]]*(export[[:space:]]+)?PLATBY_ZAPNUTE=(0|false|off)[[:space:]]*$' \
  /opt/uvarsi/uvarsi.env
```

In a browser, prove the existing old session is authenticated before the
release. Record only pass/fail, browser class, UTC time, and candidate commit.
Do not record identity data or authenticated response bodies. Record a
read-only status snapshot for uvarsi, Caddy, Taktik-mapa, the plan worker, and
cron; do not issue a service-control command for any of them.

**STOP GATE 1:** imports succeed, payments are off, health and current-week
landing pass, the second hosted app passes, and the old session works. If not,
stop before benchmark, backup, push, or deployment.

## Stage 2 — Argon2 benchmark and memory pressure

Benchmark the exact `PasswordHasher(type=Type.ID)` defaults used by the
candidate. Use a synthetic benchmark-only secret. Never use a user password.

```bash
free -m
/usr/bin/time -v /opt/uvarsi/venv/bin/python - <<'PY'
import concurrent.futures
import statistics
import time
from argon2 import PasswordHasher, Type

hasher = PasswordHasher(type=Type.ID)
sample = "auth-v3-benchmark-only-value"

def one_hash(_):
    started = time.perf_counter()
    hasher.hash(sample)
    return (time.perf_counter() - started) * 1000

serial = [one_hash(i) for i in range(7)]
with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
    concurrent = list(pool.map(one_hash, range(4)))
print("serial_median_ms=%.1f" % statistics.median(serial))
print("concurrent_max_ms=%.1f" % max(concurrent))
print("argon2 m=%s,t=%s,p=%s" % (
    hasher.memory_cost, hasher.time_cost, hasher.parallelism))
PY
free -m
```

Acceptance target: the serial median is **150–350 ms**. For the four-way
memory pressure check, `Maximum resident set size` must remain below 25% of
available RAM, swap use must not grow, and kernel logs must show no OOM event.
Inspect the OOM signal read-only with the controller-approved journal query;
do not clear or rotate logs.

If the target is missed, STOP. Do not live-edit Python or tune production in
place. Prepare a separately reviewed code change for explicit Argon2
parameters, rerun local auth tests, and restart this runbook from Stage 1.

**STOP GATE 2:** retain only timing, Argon2 parameter numbers, peak RSS,
available-memory totals, swap delta, UTC time, and pass/fail. No secret or
input value enters evidence.

## Stage 3 — SQLite online backup, integrity, and counts

Create a SQLite online backup while the application remains available. The
script prints only `PRAGMA integrity_check` and counts only—no PII and no row
values. The four canonical count labels map to users (`pouzivatelia`),
entitlements (`naroky`), sessions (`sessions_v2`), and plans (`plany`).

```bash
BACKUP="/opt/uvarsi/backups/auth-v3-pre-$(date -u +%Y%m%dT%H%M%SZ).db"
sudo install -d -m 0700 /opt/uvarsi/backups
sudo /opt/uvarsi/venv/bin/python - "$BACKUP" <<'PY'
import os
import sqlite3
import sys

source = sqlite3.connect("file:/opt/uvarsi/uvarsi.db?mode=ro", uri=True)
target_path = sys.argv[1]
temporary_path = target_path + ".in-progress"
target = sqlite3.connect(temporary_path)
try:
    source.backup(target)
    integrity = target.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise SystemExit("backup integrity failed")
    print("integrity_check=ok")
    for label, table in (
        ("users", "pouzivatelia"),
        ("entitlements", "naroky"),
        ("sessions", "sessions_v2"),
        ("plans", "plany"),
    ):
        count = target.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
        print("%s_count=%d" % (label, count))
finally:
    target.close()
    source.close()
os.chmod(temporary_path, 0o600)
os.replace(temporary_path, target_path)
PY
sudo test -s "$BACKUP"
```

Record the backup path, size, SHA-256, integrity result, and the four aggregate
counts. Restrict the evidence file to the release controller. Never attach the
database itself to a ticket or chat.

**STOP GATE 3:** the online backup exists, is mode `0600`, has a recorded hash,
passes integrity, and has all four counts. If any check fails, stop. Do not
deploy and do not attempt a database repair.

## Stage 4 — Backend release with the flag OFF

Before the controller starts its separately approved push/deployment gate,
atomically set `UVARSI_AUTH_V3=0` in `/opt/uvarsi/uvarsi.env` without displaying
that file or any other environment value. Confirm only that the key exists once
and equals `0`. The release controller then deploys the reviewed backend
candidate. This document does not authorize push, upload, SSH, or deployment.

Use the existing reviewed **standard Uvar deployment** represented by the
installed `hetzner/samopull.sh` release path. It atomically installs one app
release, restarts both uvarsi and uvarsi-plan-worker, and rejects success until
it observes a fresh heartbeat. The worker binary comes from the same reviewed release as the server.
Do not substitute `nasad.ps1`: that wider maintenance
script can manage Caddy and cron and is outside this rollout.

The standard deployment must not modify Caddy, Taktik-mapa, timers, payment
configuration, the feature flag, or any unrelated cron row. It may atomically
replace only the Uvar.si supervisor row with its bounded wrapper. Once the
controller reports the coherent server-and-worker candidate deployed with the
flag off, verify:

1. `/api/health` has the expected candidate release and current week.
2. `/co-varit-tento-tyzden` and `/api/public/landing` return valid current-week
   content without recording their full bodies.
3. The plan worker reports a fresh heartbeat: capture
   `plan_queue.heartbeat_at` before deployment, then require a later timestamp
   and `plan_queue.worker_alive=true` after deployment. The timestamp must be
   newer than the pre-deploy value, proving the restarted worker is this release.
4. The existing old session still opens `/app` and remains authenticated.
5. The second hosted app at `mapa.89.167.72.159.sslip.io` still returns success.
6. Anonymous `/api/me` does not expose auth-v3 capability while the flag is off.
7. Payments stay off.

**STOP GATE 4:** all seven checks pass. If any fails, leave the flag off, stop
the rollout, and hand control back to the release controller. Do not activate.

## Stage 5 — Guarded activation

Only after STOP GATE 4 passes may the controller atomically set
`UVARSI_AUTH_V3=1`. Confirm the single key without printing the environment
file. Activate by restarting one unit only:

```bash
sudo systemctl restart uvarsi
sudo systemctl is-active --quiet uvarsi
```

Do not run a grouped service command. This flag-only activation does not
replace binaries: do not touch Caddy, Taktik-mapa, uvarsi-plan-worker, cron,
timers, or payment configuration.

Immediately repeat health, current-week landing, fresh heartbeat, existing old
session, second hosted app, and payments-off checks. Anonymous `/api/me` must
now expose `auth_v3: true` without identity data.

**STOP GATE 5:** any failed check triggers Stage 7 immediately. No additional
mutation, registration, or device smoke is allowed first.

## Stage 6 — Separate-account smoke: desktop, mobile, and PWA

Use a dedicated test account, never the existing old-session account. On a
Windows desktop, first run read-only mode:

```powershell
.\nastroje\over_auth_v3.ps1 -BaseUrl https://uvar.si -ExpectedOrigin https://uvar.si
```

Then use an interactive secure prompt and explicitly authorize session
mutation:

```powershell
$testCredential = Get-Credential
.\nastroje\over_auth_v3.ps1 -BaseUrl https://uvar.si -ExpectedOrigin https://uvar.si `
  -AllowMutation -Credential $testCredential
```

The helper verifies password login, two simultaneous sessions, `/api/me`
capability and identity shape, current-session logout, the other session
surviving, password fallback, logout-others from the current session, the
current session surviving, and the other session becoming anonymous. It keeps
independent web sessions in memory and verifies cleanup. It never prints
credentials, raw cookies/tokens, or response bodies. Every REST request refuses
redirects; a redirect is a failed phase, never a smoke success.

Registration is not part of the normal smoke. Only when the controller has an
approved disposable mailbox and explicitly accepts one test message may it add
`-AllowDisposableRegistrationProbe` and a separate
`-DisposableRegistrationCredential`. Verify only the generic registration
response shape; never record the body.

WebAuthn is a manual browser/PWA ceremony, not a REST smoke operation. The
PowerShell helper cannot verify authenticator prompts, RP/origin UI, or the
device's user-verification ceremony. Passkey on a supported phone is required
and must be completed manually in the mobile browser or installed PWA.

Repeat the user-visible flow on mobile browser and installed PWA with separate
sessions: password login, supported-phone Passkey registration and login,
password fallback, reset flow, logout-current, and logout-others. Logout-current and logout-others are required: prove current-device logout preserves the other
device, then prove logout-others preserves the initiating device and revokes the
other device. Record only device/browser class and pass/fail. Recheck the
original old session last.

**STOP GATE 6:** desktop, mobile, PWA, required supported-phone Passkey,
logout-current, logout-others, old-session preservation, and password fallback
all pass. Any failure triggers Stage 7.

## Stage 7 — Rollback

**ROLLBACK IS FLAG OFF ONLY.** Atomically restore `UVARSI_AUTH_V3=0`, verify the
single key without printing the file, then restart only uvarsi:

```bash
sudo systemctl restart uvarsi
sudo systemctl is-active --quiet uvarsi
```

Never roll back the database. Never restore the pre-rollout SQLite backup over
the live database: auth-v3 migrations are additive and may already contain
valid post-deploy state. Do not revert data, rewrite migrated tables, or delete
sessions. Keep payments off and preserve Caddy, Taktik-mapa, plan worker, cron,
timers, and every other service unchanged.

After flag-off restart, verify health, current-week landing, fresh worker
heartbeat, existing old session, and the second hosted app. Escalate the failed
phase and sanitized evidence to the controller.

**STOP GATE 7:** rollout remains stopped until a separately reviewed fix is
ready and the controller restarts this runbook at Stage 1.

## Evidence checklist — without secrets

- [ ] Candidate commit/release identifier and UTC timestamps.
- [ ] Dependency import pass/fail; no package credentials or environment values.
- [ ] Argon2 median, parameters, available memory, peak RSS, swap delta, OOM
      pass/fail; no benchmark input.
- [ ] Backup path, mode, size, SHA-256, integrity result, and users /
      entitlements / sessions / plans counts only; no PII or row values.
- [ ] Flag-off deploy gate result and flag-on activation gate result; never the
      contents of `uvarsi.env`.
- [ ] Health release/week shape, current-week landing pass/fail, and fresh
      heartbeat timestamps; no authenticated response body.
- [ ] Existing old session, second hosted app, desktop, mobile, PWA, required
      supported-phone Passkey ceremony, reset, logout-current, logout-others,
      both session postconditions, and password fallback pass/fail only.
- [ ] Payments stay off; Taktik-mapa and Caddy were preserved and not touched.
- [ ] If used, rollback phase, reason code, flag-off verification, and post-checks.
- [ ] Explicit statement that no e-mail, password, cookie, token, challenge,
      environment value, database row, or other secret was captured.

## Platobný release — ročné Premium

Táto časť je povinná pred prvou ostrou platbou. Platí právna verzia
`2026-09-12-v5` a iba táto ponuka:

- prvých 50 úspešných prvých platieb: 39 € za prvý rok;
- ďalšie obdobie aj každý ďalší zákazník: 49 € ročne;
- ročný variant stojí 49 € a zakladajúca cena vznikne pevnou zľavou 10 € iba
  na prvej faktúre;
- žiadny trial ani mesačný plán;
- zrušenie zastaví obnovu a prístup zostane do konca zaplateného obdobia.

Nasadenie samo platby nikdy nezapne. Počas deployu musí byť v
`/opt/uvarsi/uvarsi.env` práve jeden explicitný riadok `PLATBY_ZAPNUTE=0` a
`UVARSI_PAYMENTS_ENABLED=0`; chýbajúca, duplicitná alebo nejednoznačná hodnota
release zastaví ešte pred zmenou živých súborov.

### Čo deploy chráni

- Pred prepnutím vytvorí online SQLite zálohu a overí jej integritu.
- Kandidátsky kód spustí svoje migrácie pred prvou health kontrolou. Každé
  vydanie, ktoré mení schému, musí osobitne preukázať kompatibilitu rollbacku.
- Pri chybe vráti kód, statické súbory a Uvar.si systemd jednotky.
- Automatický rollback nikdy neobnoví starú databázu cez živú databázu. Nová
  relácia, plán, webhook, nárok ani zákaznícka požiadavka sa tým nestratia.
- Databázová záloha je iba pre samostatne schválenú manuálnu obnovu po skutočnej
  dátovej havárii, nie pre rollback vydania.
- Caddy, Taktik-mapa a iné služby zostávajú mimo samopullu.

### STOP GATE — konfigurácia a verejná pripravenosť

Testovacie a živé Lemon Squeezy prostriedky musia byť oddelené. Hodnoty patria
iba do serverového `/opt/uvarsi/uvarsi.env`; nevkladajú sa do Gitu, príkazu,
chatu ani release logu. Bez vypísania hodnôt over presne tieto názvy:

| Živý režim | Testovací režim |
| --- | --- |
| `LEMON_API_KEY` | `LEMON_TEST_API_KEY` |
| `LEMON_WEBHOOK_SECRET` | `LEMON_TEST_WEBHOOK_SECRET` |
| `LEMON_STORE_ID` | `LEMON_TEST_STORE_ID` |
| `LEMON_SUBSCRIPTION_VARIANT_ID` | `LEMON_TEST_SUBSCRIPTION_VARIANT_ID` |
| `LEMON_FOUNDER_DISCOUNT_ID` | `LEMON_TEST_FOUNDER_DISCOUNT_ID` |
| `LEMON_FOUNDER_DISCOUNT_CODE` | `LEMON_TEST_FOUNDER_DISCOUNT_CODE` |

Lokálny dôkaz podpisuje tretie, od Lemonu nezávislé tajomstvo
`UVARSI_PAYMENT_SMOKE_SIGNING_SECRET`. Staré `LEMON_VARIANT_ID` a
`LEMON_CHECKOUT_URL` slúžia iba na kompatibilitu historických jednorazových
udalostí; nesmú riadiť nový ročný checkout. Krátkodobé checkout a Customer
Portal URL sa nikdy nezapisujú do env súboru, databázy ani logu.

### Presné nastavenie v Lemon Squeezy

V testovacom aj živom režime nastav samostatné prostriedky s rovnakou
ekonomikou:

1. jeden zverejnený subscription variant s cenou 49 € a intervalom jeden rok;
2. bez skúšobného obdobia a bez mesačného variantu;
3. pevnú zľavu 10 € s `duration=once`, obmedzenú iba na tento ročný variant a
   najviac 50 uplatnení;
4. Customer Portal s možnosťou zrušiť a podľa podpory providera obnoviť
   predplatné, zmeniť platobnú metódu a zobraziť faktúry;
5. payment recovery a pripomienku sedem dní pred obnovou;
6. samostatný webhook pre test a live režim s udalosťami `order_created`,
   `subscription_created`, `subscription_updated`,
   `subscription_payment_success`, `subscription_payment_failed`,
   `subscription_payment_recovered`, `subscription_cancelled`,
   `subscription_resumed`, `subscription_expired`,
   `subscription_payment_refunded` a `order_refunded`.

Otvor obe pokladne a zaznamenaj iba výsledok kontroly, nie ich podpísané URL.
Na súhrne musí byť viditeľná ročná periodicita, nulový trial, prvá zakladajúca
platba 39 € a ďalšia platba 49 €. Konečné daňové zobrazenie treba overiť priamo
v Lemon checkout pre konkrétnu testovaciu krajinu; dokumentácia nesmie vopred
tvrdiť, že 49 € daň zahŕňa, ak to pokladňa nepotvrdila.

`/api/health` musí mať správne vydanie, živého worker-a, prejdenú receptovú
bránu, schválené aktuálne cenové zdroje, funkčné spotrebiteľské workflow a
nulové nevyriešené platobné prípady. Deploy kontroluje nielen hodnotu v env
súbore, ale aj skutočný bežiaci proces: `recipe_engine.payments_enabled` musí
byť `false`. Pred vytvorením prvého markeru smie zostať iba opraviteľný
`subscription_smoke_*` blocker. Chýbajúca alebo poškodená readiness sekcia je
chyba, nie zelený stav.

### Úplný testovací životný cyklus

Použi čistý Uvar.si účet a Lemon Squeezy Test mode. Produkčné príznaky musia
počas celého testu zostať `PLATBY_ZAPNUTE=0` a
`UVARSI_PAYMENTS_ENABLED=0`. Ročný obchodný test a zrýchlený test budúcich
webhookov sú dve oddelené veci; denný test sa nikdy nesmie označiť za ročnú
obnovu.

Okrem ročného testovacieho variantu vytvor samostatný zverejnený Test-mode
subscription variant za presne 1 € denne, bez trialu a bez zľavy. Použi preň
samostatné webhook tajomstvo a nastav iba na serveri:

```text
LEMON_TEST_LIFECYCLE_PROBE_VARIANT_ID=<denný-testovací-variant>
LEMON_TEST_LIFECYCLE_PROBE_WEBHOOK_SECRET=<samostatné-tajomstvo>
LEMON_TEST_LIFECYCLE_PROBE_PRICE_CENTS=100
```

Variant musí patriť do rovnakého testovacieho store ako ročný variant, ale jeho
ID aj webhook tajomstvo musia byť odlišné od ročných aj živých hodnôt.

1. Spusti `payment-lifecycle-probe.py annual-prepare`. Nástroj si e-mail vypýta
   skryto, overí čistý účet a presnú ročnú ekonomiku a iba v interaktívnom
   termináli zobrazí krátkodobú Test-mode URL. V pokladni musí byť 39 € teraz,
   49 € o rok, automatická obnova a žiadny trial. Dokonči testovací nákup.
2. Po príchode webhookov spusti `annual-process`. Nástroj spracuje iba udalosti
   presného testovacieho účtu a pokusu. `annual-status` vypíše iba bezpečné
   súhrnné fakty, nie e-mail, URL ani provider ID.
3. V Customer Portal zruš a znovu obnov ročné testovacie predplatné; po každom
   kroku spusti `annual-process`. Potom vykonaj úplnú Test-mode refundáciu a
   znovu spracuj frontu. Over aj rekonciliáciu a nulový počet otvorených
   prípadov. Tým sa overí reálny nákup za 39 €, ďalšia zmluvná cena 49 €,
   zrušenie, obnovenie, refundácia, portál a ročná doménová logika. Netvrdí sa,
   že už prebehla skutočná ročná obnova.
4. Spusti `payment-lifecycle-probe.py prepare`, otvor zobrazenú dennú Test-mode
   pokladňu a dokonči nákup. Nástroj uloží iba jednosmerný odtlačok náhodného
   behu; krátkodobú URL ani surový token neuloží.
5. Spusti `payment-lifecycle-probe.py process` a potom `status`. Počiatočná
   platba sama nestačí. Počkaj na prvú skutočnú dennú obnovu vytvorenú Lemonom
   nasledujúci deň a znovu spusti `process`. Obnova sa overí aj cez Lemon API a
   musí patriť presne tomuto dennému variantu a behu.
6. Až po skutočnej dennej obnove použi v Lemon Test-mode Dashboard funkciu
   `Simulate event` pre neúspešnú platbu, recovery, zrušenie, obnovenie,
   expiráciu a refundáciu. Po každej skupine udalostí spusti `process` a
   `status`. Simulované udalosti dokazujú spracovanie webhookov, nie ročnú
   fakturáciu. Bez skutočnej dennej obnovy zostáva brána červená.
7. Keď `status` oznámi úplný denný lifecycle a ročný účet obsahuje všetky
   vyššie uvedené dôkazy, spusti interaktívny `payment-smoke.py`. Ten načíta
   iba bezpečné súhrny, ešte raz overí živý aj testovací ročný variant a vytvorí
   schema-5 marker viazaný na aktuálne vydanie:

```bash
cd /opt/uvarsi
./venv/bin/python ./payment-smoke.py
```

Nástroj overí presný živý aj testovací store, ročný variant 49 €, nulový trial,
zľavu 10 € s `duration=once`, limit 50 a väzbu na variant. Potom skontroluje
všetky vyššie uvedené lokálne udalosti, faktúry, stavy, portál, podpis webhooku,
rekonciliáciu a nulové otvorené prípady. Zapíše podpísaný marker
`/var/lib/uvarsi/payment-smoke.json` s právami `0600`. Marker neobsahuje e-mail,
provider ID ani krátkodobú URL; je viazaný na vydanie a odtlačky test/live
konfigurácie a najneskôr po 24 hodinách sa musí obnoviť. Potom spusti
`payment-lifecycle-probe.py cleanup`; musí dostať presnú potvrzovaciu vetu a
platný schema-5 marker a odstráni iba daný denný testovací beh.

Pred samostatným schválením produkcie vytvor aktiváciu z čerstvého markeru:

```bash
cd /opt/uvarsi
./venv/bin/python ./payment-smoke.py --authorize-activation
```

Vznikne podpísaný `/var/lib/uvarsi/payment-activation.json`. Tento krok nič
neúčtuje a nemení ani jeden platobný príznak. Kým sú platby vypnuté, aktivácia
platí iba pre toto vydanie a expiruje najneskôr po siedmich dňoch.

Po zapnutí oboch príznakov (`PLATBY_ZAPNUTE=1`, `UVARSI_PAYMENTS_ENABLED=1`)
smoke ani lifecycle sonda bežať nesmú, preto checkout už nevyžaduje čerstvý
smoke marker: rozhoduje jednorazová aktivácia (podpis a odtlačky live/test
konfigurácie) a živé readiness kontroly. Nové vydanie ani vek aktivácie
checkout nezavrú. Zmena ekonomiky, identít alebo tajomstiev aktiváciu stále
zneplatní — vtedy treba platby vypnúť, zopakovať smoke a aktiváciu.

Referencie poskytovateľa: [Test mode](https://docs.lemonsqueezy.com/help/getting-started/test-mode),
[testovanie webhookov](https://docs.lemonsqueezy.com/guides/developer-guide/webhooks)
a [Subscription lifecycle](https://docs.lemonsqueezy.com/help/products/subscriptions),
[Webhook events](https://docs.lemonsqueezy.com/help/webhooks/event-types),
[Customer Portal](https://docs.lemonsqueezy.com/help/online-store/customer-portal)
a [Issue a refund](https://docs.lemonsqueezy.com/api/orders/issue-refund).

### Posledná brána majiteľa

Po smoke teste a podpise aktivácie znovu načítaj `/api/health`.
`payment_readiness.ready` musí byť `true`, `blockers` prázdne a oba príznaky
stále `0`. Zaznamenaj iba vydanie, čas a výsledky brán — nikdy kľúče, cookie,
e-mail, provider ID ani podpísanú URL.

`PLATBY_ZAPNUTE=1` sa smie nastaviť až po samostatnom výslovnom schválení majiteľa
po predložení cien, právnej verzie, dôkazu zdrojov, testovacieho
nákupu, lifecycle markeru, otvorených prípadov a health blokátorov. Po zapnutí
okamžite over health, checkout summary a jednu bezpečnú požiadavku bez
dokončenia platby. Ak readiness nie je zelená, checkout ostane serverom
zablokovaný aj pri chybne zapnutom flage.

Ostrú prevádzku platieb potvrď na serveri jedným súborom — bez neho sa
zapnuté príznaky berú ako chybný stav a dozorca, zber aj samopull ostanú
zablokované (fail-closed):

```bash
echo "schválené majiteľom $(date -I)" > /opt/uvarsi/.platby_ostra_prevadzka
```

Platí iba spolu s `PLATBY_ZAPNUTE=1` **a** `UVARSI_PAYMENTS_ENABLED=1` (každý
práve raz) a bežiacim procesom, ktorý platby naozaj hlási ako zapnuté.
Polovičné nastavenie zostáva zablokované.

Pri incidente urob flag-only rollback: nastav `PLATBY_ZAPNUTE=0` aj
`UVARSI_PAYMENTS_ENABLED=0` a reštartuj iba Uvar.si. Databázu ani release
nevracaj. Zastavia sa nové checkouty, ale webhooky, Customer Portal,
rekonciliácia, zrušenia, refundácie a existujúce nároky musia ďalej fungovať.

## Tesco bridge — bezpečné nastavenie a release gate

Tesco bridge má dva oddelené typy tajomstiev. Dlhodobý Cloudflare API token
umožňuje serveru spravovať iba existujúci Worker `uvarsi-tesco-bridge`.
Krátkodobé runtime tajomstvá `BRIDGE_SECRET` a `WORKER_RELEASE` vytvára a mení
výhradne serverová opravná transakcia; `TOKEN_SECRET` zdedí nová Worker verzia
bez čítania jeho hodnoty. Žiadna z týchto hodnôt nesmie byť v príkaze, commite,
tickete, chate, release reporte ani na notebooku operátora.

### 1. Jednorazový scoped Cloudflare API token

V Cloudflare Dashboard otvor **Account API tokens → Create token** a vytvor
account-owned token s touto jedinou politikou:

- účet: presný účet **PUMAR**,
- produkt/resource: **Individual Worker** `uvarsi-tesco-bridge`,
- rola: **Editor**.

Tokenu nepridávaj DNS, Workers Routes, Admin, KV, R2, D1, billing ani
token-management oprávnenia. Worker už existuje a oprava nemení Routes ani
Custom Domains, preto širší product-level alebo account-level prístup nie je
potrebný. Referenčný model rolí je v oficiálnej dokumentácii
`https://developers.cloudflare.com/workers/authorization/workers/`.

Token vlož iba priamo na Hetzneri do skrytého TTY promptu:

```text
ssh -t jarvis 'sudo /opt/uvarsi/uvarsi-deploy-state.sh install-cloudflare-token'
```

Skript pred uložením token online overí a atomicky ho uloží do
`/etc/uvarsi/secrets/cloudflare-worker-token`. Adresár má práva `0700`, súbor
`0600`, vlastníkom je root. Token nevkladaj do argumentu, environmentu ani
súboru na PC a nevypisuj ho cez `cat`. Nasadenie, záloha ani rollback tento
súbor nikdy nekopírujú.

Overenie bez zobrazenia hodnoty:

```text
ssh jarvis 'sudo /opt/uvarsi/uvarsi-deploy-state.sh verify-cloudflare-token'
```

Úspešný výstup je iba stabilný stav `cloudflare_token_ok`. Pri rotácii najprv
vytvor, nainštaluj a over nový token. Starý token odvolaj v Cloudflare až po
úspešnom overení nového.

### 2. Kontrolovaná serverová oprava

Pred opravou musia byť `PLATBY_ZAPNUTE=0` aj
`UVARSI_PAYMENTS_ENABLED=0` v súbore aj v bežiacom procese. Potom spusti:

```text
ssh jarvis 'sudo /opt/uvarsi/uvarsi-deploy-state.sh repair-tesco-bridge'
```

Rovnaký serverový príkaz volá aj lokálny wrapper
`ops/repair_tesco_bridge.ps1`; na notebooku už nie je OAuth ani lokálny
Cloudflare deploy. Oprava pod jedným `flock` zámkom najprv diagnostikuje stav.
Zdravý bridge nerotuje. Opraviteľný nesúlad vytvorí presne jednu novú Worker
verziu z nasadeného súboru `/opt/uvarsi/tesco-bridge-worker.js`, zdedí iba
`TOKEN_SECRET`, vytvorí nový release-bound `BRIDGE_SECRET`, nasadí presné
version ID a atomicky zosúladí `/opt/uvarsi/uvarsi.env`. Pri chybe obnoví
predošlú Worker verziu aj serverovú konfiguráciu; databázu ani posledný platný
bloček nevracia.

Po oprave musí prejsť autentifikovaný bridge check, ohraničený supervisor a
`check-readiness`. Reportuj iba čas, Worker, release/version ID a stabilný
výsledok. Nikdy nereportuj token, bridge secret, HTTP response body ani obsah
env súboru. Automatickú samoopravu dozorcom nezapínaj.

### 3. Štvorhodinová poistka dozorcu

`nasad.ps1` aj samopull tento riadok skutočne nainštalujú a overia. Odstránia
iba presne rozpoznané Uvar.si riadky; ostatné záznamy vrátane Taktik-mapa
zachovajú. Čítanie crontabu musí uspieť pred každou zmenou — prechodná chyba sa
nikdy nesmie zameniť za prázdny crontab. Pred živou zmenou sa s právami `0600`
odloží celý crontab. Inštalácia odovzdá `crontab` jeden úplný kandidátsky súbor
a rollback zloží nový kandidát z aktuálnych nespravovaných riadkov a pôvodných
spravovaných riadkov Uvar.si. Preto zachová aj cudzí riadok pridaný počas
deployu a nevráti cudzí riadok, ktorý medzitým oprávnene zmizol:

```text
0 0-1,5-21 * * * /opt/uvarsi/uvarsi-deploy-state.sh run-supervisor >> /var/log/uvarsi.log 2>&1
```

Rovnaký vstup používa samopull ešte pred označením release za úspešný. Pred
spustením znovu overí platby OFF, bridge aj presný rozvrh. TERM odošle po
14 100 sekundách a po najviac 300 sekundách čakania pošle KILL, takže absolútny
strop procesu zberu a zostavenia bločku je 14 400 sekúnd, nie 14 700. Obsadený
`flock` skončí osobitným dočasným kódom 75; wrapper vtedy nevytvorí značku
úspechu, ale paralelný naplánovaný pokus bezpečne nič nemení. Timeout
neobnovuje databázu zo zálohy: kandidát žije v stagingu, takže aktívne ceny a
`landing_data.json` zostanú poslednou overenou verziou a nové auth, zákaznícke,
špajzové, plánové či platobné riadky sa nestratia.

### 4. Povinný smoke a rollback

Pred živou zmenou musí prejsť `check-bridge`. Po reštarte deploy najprv so
stále vypnutými platbami synchronne spustí `run-supervisor` a až potom vyhodnotí
striktnú pripravenosť. Prvý rollout preto môže nahradiť staré alebo
agregátorové dáta oficiálnym stagingom namiesto toho, aby sa na nich zacyklil.
Po ohraničenom behu musí prejsť:

```text
sudo /opt/uvarsi/uvarsi-deploy-state.sh check-readiness
```

Brána je tichá a fail-closed. Overí platby OFF v súbore aj procese, dostupný
zamknutý bridge, aktívnu appku a worker s čerstvým heartbeat, presne jeden
bezpečný cron riadok a čerstvú značku úspešného ohraničeného behu. Ďalej
vyžaduje Kaufland/Tesco/Lidl po najmenej 20 aktuálnych ponúk z presne povolených
oficiálnych source kinds, reálne oficiálne URL v každom aktívnom aj staging
riadku, zhodné aktívne a staging dáta/fingerprinty a HTTP úspech Taktik-mapa.
Aktuálny trojjedlový bloček musí mať v každom jedle položku, kladné rozumné ceny
a súčty, presnú aritmetiku, aktuálne `valid_from`/`valid_to`, auditovateľné
source URL/strany a `offer_key` existujúce v aktívnych cenách. Pre každý
`offer_key` sa proti presnému aktívnemu DB riadku kontroluje názov, jednotka,
množstvo, akciová a pôvodná cena, zľava aj všetky podmienky a ceny vernostného
programu. Pri predaji na váhu zostáva množstvo jedným váženým nákupom; súčet
riadku určí skutočný cenový násobok hmotnosti a pôvodná aj vernostná cena sa
znovu vypočítajú z rovnakého násobku. Ostatné súčty sa počítajú ako cena
balenia krát množstvo. Nezmenený staging
fingerprint sa pri opakovaní znovu použije pred importom Anthropic klienta,
takže nevznikne ďalšie platené volanie ani rozpočtová rezervácia.

Ak niektorá brána zlyhá, release sa nesmie označiť za úspešný. Automatický
rollback vracia iba kód, statické Uvar.si súbory, jednotky a pôvodné spravované
riadky Uvar.si zo snímky crontabu. Aktuálne nesúvisiace riadky zachová. Nevracia `uvarsi.db`,
`landing_data.json` ani žiadne používateľské dáta a nedotýka sa Caddy ani
Taktik-mapa. Ak zber alebo prísna brána zlyhá, release sa neoznačí za úspešný a
platby ostanú vypnuté.

---

# Prevádzka: zálohy, monitoring a obnova

Táto časť je iba dokumentácia. Vychádza zo zdrojov v repozitári (odkazy
`súbor:riadok`); nič z toho sa pri jej písaní nespúšťalo a na server sa
nepristupovalo. Čo repozitár neukazuje, je označené `[DOPLNIŤ]` a zhrnuté v
zozname na konci.

## Zálohy

**Čo sa zálohuje.** Iba SQLite databáza `uvarsi.db` (východzia cesta
`/opt/uvarsi/uvarsi.db`, `app/server.py:270`; `hetzner/zaloha.sh:33-34`).
Skript to zdôvodňuje tým, že tabuľka `naroky` je jediný záznam o zaplatených
nárokoch (`hetzner/zaloha.sh:5-7`). Zálohový skript nezálohuje
`landing_data.json`, súbory prostredia ani konfiguráciu Caddy; repozitár o ich
zálohe nič nehovorí (pozri `[DOPLNIŤ]`).

**Ako.** `hetzner/zaloha.sh` robí snímok cez `VACUUM INTO` (nie obyčajnú
kópiu súboru; `hetzner/zaloha.sh:9-13`, `:61-71`). Kópia sa hneď otvorí,
prejde `PRAGMA integrity_check` a prečíta sa z nej `naroky`
(`hetzner/zaloha.sh:80-99`). Až potom sa premenuje na finálny názov
`uvarsi-RRRR-MM-DD.db` (`hetzner/zaloha.sh:56`, `:107`). Pri chybe sa kópia
zahodí a pošle sa upozornenie cez ntfy (`hetzner/zaloha.sh:73-76`, `:101-104`).

**Kedy a kam.** Cron `30 3 * * *` (`hetzner/uvarsi-deploy-state.sh:900-902`),
log `/var/log/uvarsi-zaloha.log` (`hetzner/zaloha.sh:30`). Cieľový adresár
je `/var/backups/uvarsi` (`hetzner/zaloha.sh:35`); `nasad.ps1:472` ho vytvára.
Prvá záloha sa spúšťa hneď pri nasadení (`nasad.ps1:521-525`).

**Retencia.** Predvolene 14 nočných záloh (`UVARSI_DRZAT`,
`hetzner/zaloha.sh:37`); staršie sa mažú iba podľa vzoru `uvarsi-*.db` vo
vlastnom adresári (`hetzner/zaloha.sh:110-117`).

**Čo repozitár neukazuje.** Záloha leží na tom istom serveri
(`/var/backups/uvarsi`). Kópia mimo servera, jej umiestnenie a šifrovanie
v repozitári nie sú: `[DOPLNIŤ]`. Test obnovy zo zálohy podľa
harmonogramu tiež nie je v repozitári doložený: `[DOPLNIŤ]`.

**Ručná záloha pred rizikovým zásahom** je popísaná vyššie v Stage 3
(`docs/prevadzka.md`, sekcia „SQLite online backup“).

## Monitoring

### `/api/health`

Endpoint `GET /api/health` (`app/server.py:5698-5752`) vracia okrem
pôvodných kľúčov (`vydanie`, `tyzden`, `pocet`, `ponuky_podla_obchodu`,
`naklady`, `predpocet`, `platby`, `plan_queue`, `recipe_engine`,
`payment_readiness`, `dozorca`) aj súhrn:

- `stav`: `ok` alebo `degradovane`,
- `problemy`: zoznam dôvodov, ktorý môže obsahovať:
  - `worker_nebezi` – worker plánov nie je živý (`app/server.py:5739-5740`),
  - `fronta_zaseknuta` – fronta má blokujúci kód (`app/server.py:5741-5742`),
  - `chybaju_data_tyzdna` – pre aktuálny týždeň nie sú žiadne ponuky
    (`app/server.py:5743-5744`).

**HTTP stav ostáva 200 aj pri `degradovane`**, lebo nasadzovacie skripty
berú iný kód ako zlyhanie (`app/server.py:5745`; `hetzner/samopull.sh:273`
používa `curl -f`). Monitor preto musí čítať telo odpovede, nie iba kód.

**Čo `stav` nepokrýva** (hodnoty sú v odpovedi, ale do `problemy` sa nepremietajú):

- čerstvosť dozorcu: `dozorca.fresh` (`app/server.py:5752`, výpočet
  `_supervisor_health`, `app/server.py:5656-5695`),
- nevybavené vrátenia platieb: `platby.nevybavene_vratky` (kľúč `platby`, `app/server.py:5749`; `app/platby.py:1704`),
- blokujúce stavy receptového enginu: `recipe_engine` (`app/server.py:5750`).

**Žiadny monitor `stav` zatiaľ nečíta.** V `hetzner/dozorca.sh`,
`hetzner/samopull.sh`, `hetzner/uvarsi-deploy-state.sh` ani `nasad.ps1` sa
nenachádza čítanie kľúča `stav` ani `problemy` z `/api/health` (nález
z prehľadania zdrojov); `samopull.sh` kontroluje iba to, že endpoint odpovie
(`hetzner/samopull.sh:271-276`). Externý monitor dostupnosti (napr. pravidelné
volanie `https://uvar.si/api/health` zvonka) a príjemca upozornení naň:
`[DOPLNIŤ]`.

### Čo už monitoring v repozitári robí

| Mechanizmus | Čo robí | Zdroj |
|---|---|---|
| Dozorca (cron `0 0-1,5-21 * * *` cez `uvarsi-deploy-state.sh run-supervisor`) | Kontroluje, či bloček sedí na aktuálny týždeň; opakuje zber, max. 6 pokusov za deň, upozorní po 2 neúspechoch | `hetzner/dozorca.sh:2-12`, `:28-29`, `:63-64`; `hetzner/uvarsi-deploy-state.sh:896-898` |
| Dozorca číta `plan_queue` a `recipe_engine` z `/api/health` (`127.0.0.1:8090`) | Upozornenia na zaseknutú frontu plánov a receptový engine | `hetzner/dozorca.sh:48`, `:227-267`, `:298-340` |
| Upozornenia cez ntfy.sh | Chyba zálohy, zálohy bez overenia, výpadky zberu | `hetzner/zaloha.sh:41-44`, `hetzner/dozorca.sh:71`; téma sa dá prepísať v `/opt/uvarsi/dozorca.env` (`hetzner/dozorca.sh:58-61`) |
| Predčítanie letákov (dozorca, každé 4 h v ustálenom stave) | Nájde ohlásené budúce letáky Lidla a Tesca, zapíše ich dátumy do kalendára `letaky_kalendar` a prečíta ich vopred; v deň platnosti ich zberač zverejní bez ďalšieho čítania. Od 18:00 upozorní, ak zajtrajší leták nie je pripravený | `hetzner/dozorca.sh` (`predcitaj_letaky`), `app/zbierac_akcii.py` (`prefetch_upcoming_leaflets`) |
| Samopull (cron každých 10 min) | Po novom vydaní overí health, pri nezhode vráti predošlú verziu a upozorní | `hetzner/samopull.sh:2-9`, `:271-276`, `:355-368` |
| Kontrola zmeny slovenského dňa (na konci každého behu samopullu) | Podľa Europe/Bratislava, v zime aj v lete a pri sviatočných posunoch, zverejní vopred overené letáky Lidla a Tesca a oficiálne ponuky Kauflandu. Bezplatný pokus opakuje najskôr o 20 minút, existujúceho dozorcu spúšťa najviac raz za hodinu; oba najviac 6-krát denne pre to isté vydanie. Cron sa nemení. Vypnutie: UVARSI_ZMENA_DNA=0 | `app/zmena_dna.py`, `hetzner/uvarsi-deploy-state.sh run-day-change` |
| Rekonciliácia platieb (cron `5 * * * *`) | Hodinová kontrola platieb, log `/var/log/uvarsi-platby.log` | `hetzner/uvarsi-deploy-state.sh:904-906` |
| `check-readiness` | Brána pripravenosti po nasadení (platby OFF, appka, worker, cron, čerstvé dáta) | `hetzner/uvarsi-deploy-state.sh:2218`; opis v časti „Povinný smoke a rollback“ vyššie |
| Platobné smoke skripty | `payment-smoke.py`, `payment-lifecycle-probe.py` (platby ostávajú vypnuté, `PLATBY_ZAPNUTE=0`) | `hetzner/payment-smoke.py`, `hetzner/payment-lifecycle-probe.py` |

Ktorý z týchto upozornení reálne prichádza majiteľovi a kto ho sleduje
(príjemca ntfy, dosah mimo pracovného času): `[DOPLNIŤ]`.

Služby bežia pod systemd s `Restart=always` (`hetzner/uvarsi.service:13`,
`hetzner/uvarsi-plan-worker.service:12`), aplikácia na `127.0.0.1:8090`
(`hetzner/uvarsi.service:12`).

## Postup obnovy

Postup vychádza z návodu v hlavičke skriptu (`hetzner/zaloha.sh:23-27`).
Vykonáva ho človek na serveri; tento dokument ho nespúšťa.

1. Rozhodni, ktorú zálohu použiť: súbory `/var/backups/uvarsi/uvarsi-RRRR-MM-DD.db`
   (`hetzner/zaloha.sh:35`, `:56`). Tieto súbory prešli `integrity_check`
   ešte pri vzniku (`hetzner/zaloha.sh:80-99`).
2. Zastav appku: `systemctl stop uvarsi` (`hetzner/zaloha.sh:24`). Worker
   plánov je samostatná služba `uvarsi-plan-worker`
   (`hetzner/uvarsi-plan-worker.service`); či ho treba zastaviť tiež, je
   `[DOPLNIŤ]` (skript to nespomína).
3. Pred prepísaním si ulož aktuálnu (poškodenú) databázu bokom; repozitár to
   neprikazuje, je to opatrnosť navyše.
4. Skopíruj zálohu na `/opt/uvarsi/uvarsi.db` (`hetzner/zaloha.sh:25`).
5. Zmaž `uvarsi.db-wal` a `uvarsi.db-shm` (`hetzner/zaloha.sh:26`), aby sa
   nepoužili zvyšky starého žurnálu.
6. Spusti appku: `systemctl start uvarsi` (`hetzner/zaloha.sh:27`).

Pri neúspešnom nasadení kódu sa databáza **nevracia**: automatický rollback
vracia iba kód, statické súbory, jednotky a cron (časť „Povinný smoke a
rollback“ vyššie; `hetzner/samopull.sh:355-368`). Obnova databázy je vždy
ručné rozhodnutie.

Dáta, ktoré záloha neobsahuje (`landing_data.json`, `/opt/uvarsi/*.env`,
konfigurácia Caddy), sa týmto postupom neobnovia: `[DOPLNIŤ]`.

## Overenie po obnove

1. `systemctl is-active uvarsi` a `uvarsi-plan-worker`
   (`hetzner/samopull.sh:280` používa rovnakú kontrolu pre worker).
2. `curl -fsS localhost:8090/api/health` (`hetzner/samopull.sh:273`) a v
   odpovedi skontroluj `stav` = `ok`, prázdne `problemy`, `vydanie` zhodné
   s nasadeným súborom `VERSION` (`app/server.py:5747`).
3. Skontroluj `platby` (`nevybavene_vratky` má byť 0, podobne `cakajucich_tiel`; docstring `app/server.py:5714-5717`; `app/platby.py:1702-1705`) a `dozorca.fresh`.
4. Over, že tabuľka `naroky` obsahuje očakávaný počet riadkov. Odporúčaná
   kontrola je taká istá ako pri zálohe (`hetzner/zaloha.sh:88-92`).
5. Spusti `uvarsi-deploy-state.sh check-readiness`
   (`hetzner/uvarsi-deploy-state.sh:2218`; popis brány vyššie). Platby musia
   ostať vypnuté (`PLATBY_ZAPNUTE=0`).
6. Prihlás sa testovacím účtom cez magic link a over, že sa načíta profil a
   plán (zákaznícke cesty podľa `agents/uvarsi-release-gatekeeper/SKILL.md`).
7. Ak sa po obnove stratili zákazníkom zaplatené nároky vzniknuté po čase zálohy
   (maximálne ~24 hodín podľa nočného rozvrhu), postup ich dohľadania
   z platobného poskytovateľa je `[DOPLNIŤ]`.

## Zoznam `[DOPLNIŤ]` (prevádzka)

- Kópia zálohy mimo servera: kam, ako často, šifrovanie.
- Doložený test obnovy zo zálohy a jeho frekvencia.
- Zálohovanie `landing_data.json`, súborov prostredia a konfigurácie Caddy.
- Či pri obnove treba zastaviť aj `uvarsi-plan-worker`.
- Externý monitor `/api/health` (čítanie `stav`/`problemy`), jeho nástroj a
  interval.
- Príjemca a dosah upozornení z ntfy a postup mimo pracovného času.
- Postup dohľadania nárokov vzniknutých po poslednej zálohe.
- RPO/RTO (prijateľná strata dát a čas obnovy): v repozitári nie sú definované.


## Súkromný kanál upozornení a záloha mimo servera

**Upozornenia (ntfy).** Predvolená téma je v kóde, teda verejná. Na serveri
nastav vlastnú, náhodnú tému — kód ju prečíta sám (dozorca, samopull, záloha
aj appka po reštarte):

```bash
openssl rand -hex 16 | sed 's/^/uvarsi-/' > /opt/uvarsi/ntfy_topic
cat /opt/uvarsi/ntfy_topic   # túto tému si odober v aplikácii ntfy
systemctl restart uvarsi
```

**Záloha mimo servera.** `zaloha.sh` po nočnej overenej zálohe pošle kópiu cez
rsync/ssh, keď existuje `/opt/uvarsi/zaloha.env`:

```bash
ZALOHA_VZDIALENA=u123456@u123456.your-storagebox.de:uvarsi/
ZALOHA_SSH_PORT=23
ZALOHA_SSH_KLUC=/root/.ssh/uvarsi_zaloha
```

Kým nie je nastavená, príde každú nedeľu pripomienka. Obnova: stiahni súbor
`uvarsi-RRRR-MM-DD.db` z cieľa a postupuj podľa hlavičky `hetzner/zaloha.sh`.

**Odmietnuté vydanie.** Keď nové vydanie neprejde a samopull ho vráti, zapíše
jeho SHA do `/opt/uvarsi/.odmietnute_sha` a ten istý commit už neskúša znova.
Ďalší pokus príde s ďalším commitom (oprava). Samopull drží 10 najnovších
vydaní v `/opt/uvarsi/releases`; staršie maže.

**Disk a zablokovaný týždeň.** Dozorca upozorní raz denne, keď je disk
zaplnený na 90 % a viac, a každé 4 hodiny pripomína týždeň zablokovaný
štrukturálnou chybou, kým trvá.

## Kalendár letákov a predčítanie

Obchody zverejňujú nový leták pár dní pred začiatkom jeho platnosti: Lidl
v piatok na pondelok, sviatky a Vianoce dátumy posúvajú. Dozorca preto každé
4 hodiny (v ustálenom stave) spustí `zbierac_akcii.py --prefetch`:

1. pre Lidl a Tesco nájde letáky ohlásené na najbližších 7 dní,
2. ich identitu a dátumy platnosti zapíše do tabuľky `letaky_kalendar`,
3. každý nový leták prečíta vopred (to isté platené čítanie, ktoré by inak
   bežalo v deň platnosti, iba skôr; najviac 2 pokusy na leták),
4. v deň platnosti zberač overí, že leták sa odvtedy nezmenil (odtlačok
   strán), a zverejní ho bez ďalšieho čítania. Ak sa zmenil, prečíta ho znova.

Ak večer (od 18:00) zajtrajší leták chýba alebo nie je prečítaný, príde jedno
upozornenie za deň „Uvar.si: zajtrajší leták nie je pripravený“.

Kalendár si pozrieš na serveri:

```
cd /opt/uvarsi/app && set -a && . /opt/uvarsi/uvarsi.env && set +a && /opt/uvarsi/venv/bin/python zbierac_akcii.py --kalendar
```

Vypnutie (iba pri incidente): `UVARSI_PREDCITANIE=0` v prostredí dozorcu.
Kaufland sa nepredčítava — jeho oficiálny prehľad je zadarmo a zber ho v deň
zmeny načíta za pár sekúnd.

